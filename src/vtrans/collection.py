"""播放列表 → 一个多 P 稿件，**整个列表是一个任务**。

任务 ID 就是播放列表 ID（`PLoxfqGRSN_...`），不是 16 个 video_id。分 P 是
这个任务的内部明细，`vtrans status` 里只占一行。

三段式，中间有一道硬闸门：

    pending ──展开──> preparing ──全部就绪──> ready ──一次投稿──> published ──> done

- **preparing**：各分 P 并行下载/翻译。这一段可以失败、可以重跑，
  集合停在这里，绝不投稿。
- **ready**：所有分 P 都译完了。**只有到达这里才投稿**——「等所有文件
  ready 再一次性投放」。
- **published → done**：一次 `biliup upload` 带全部文件，审核后逐 P 推字幕。

为什么要有 ready 这道闸门：多 P 投稿只有「一次请求带全部文件」这一种语义，
中途投了就没法补（只能 append，那是另一个稿件）。所以宁可等齐。

失败处理：某些分 P 准备失败时，集合停在 preparing 并记录失败清单，不投稿。
修好后重跑同一个命令即可，已成功的不重下不重译。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import log as log_mod
from . import playlist as playlist_mod
from . import publish as publish_mod
from .bili import BiliClient
from .config import LAN_EN, LAN_ZH, Config
from .domain import DomainProfile
from .pipeline import Pipeline, PipelineError
from .state import Collection, CollectionState, Job, State, Store
from .translate import Translator


@dataclass
class PartOutcome:
    """一个分 P 的处理结果。"""

    video_id: str
    part_index: int
    title: str
    ok: bool = True
    error: str | None = None
    job_dir: Path | None = None
    video_path: Path | None = None


@dataclass
class CollectionResult:
    """整个播放列表任务的结果。"""

    collection_id: str
    playlist_title: str
    parts: list[PartOutcome] = field(default_factory=list)
    state: CollectionState | None = None
    bvid: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def failed_parts(self) -> list[PartOutcome]:
        return [p for p in self.parts if not p.ok]

    @property
    def done_parts(self) -> list[PartOutcome]:
        return [p for p in self.parts if p.ok]


def run_collection(
    config: Config,
    profile: DomainProfile,
    playlist_url: str,
    *,
    dry_run: bool = False,
    jobs: int | None = None,
    store: Store | None = None,
    require_all: bool = True,
) -> CollectionResult:
    """跑一个播放列表任务。

    `require_all=True`（默认）时，任一分 P 失败都不投稿，集合停在 preparing；
    设 False 则用成功的分 P 先投一版（之后可用 append 补）。
    """
    config.ensure_dirs()
    config.apply_gates()

    playlist = playlist_mod.expand(config, playlist_url)
    if not playlist.entries:
        raise PipelineError(f"播放列表为空：{playlist_url}")

    owns_store = store is None
    store = store or Store(config.db_path)
    try:
        collection = _ensure_collection(store, playlist)
        if collection.state == CollectionState.DONE:
            log_mod.log(f"{collection.collection_id} 已完成，跳过")
            return _result_from_store(store, collection)
        if collection.state == CollectionState.FAILED:
            raise PipelineError(
                f"集合 {collection.collection_id} 处于失败状态，"
                f"先 `vtrans retry {collection.collection_id}` 重置"
            )

        # 已投稿的集合：可能还差几个分 P 没追加上去（601 中断），
        # 先补齐再推字幕。bvid 已存在时 _publish_parts 会走断点续传。
        if collection.state in (
            CollectionState.PUBLISHED,
            CollectionState.READY,
        ):
            if collection.state == CollectionState.PUBLISHED:
                parts = store.parts(collection.collection_id)
                missing = [
                    job
                    for job in parts
                    if job.state not in (State.PUBLISHED, State.SUBTITLE_PUSHED, State.DONE)
                    and job.state != State.FAILED
                ]
                if missing:
                    log_mod.log(
                        f"稿件 {collection.bvid} 还差 {len(missing)} 个分 P，"
                        "先补齐再推字幕"
                    )
                    collection = store.get_collection(collection.collection_id) or collection
                else:
                    return _finish_published(
                        config, profile, store, collection, playlist
                    )

        # ---- 准备阶段：各分 P 并行跑到 translated ----
        store.advance_collection(
            collection.collection_id,
            CollectionState.PREPARING,
            "开始准备各分 P",
        )
        outcomes = _prepare_parts(config, profile, store, playlist, jobs=jobs)
        ready = [o for o in outcomes if o.ok]
        failed = [o for o in outcomes if not o.ok]
        store.advance_collection(
            collection.collection_id,
            CollectionState.PREPARING,
            f"{len(ready)}/{len(outcomes)} 就绪"
            + (f"，{len(failed)} 失败" if failed else ""),
            total=len(outcomes),
            ready=len(ready),
            failed=len(failed),
        )

        result = CollectionResult(
            collection_id=collection.collection_id,
            playlist_title=playlist.title,
            parts=outcomes,
        )

        if not ready:
            message = "所有分 P 都失败了，无法投稿"
            store.fail_collection(collection.collection_id, message)
            result.error = message
            result.state = CollectionState.FAILED
            return result

        # ---- 闸门：等齐才投 ----
        if failed and require_all:
            message = (
                f"{len(failed)} 个分 P 未就绪（"
                + ", ".join(f"P{o.part_index}" for o in failed)
                + "），已暂停投稿。修好后重跑同一命令，已完成的分 P 不会重做"
            )
            store.advance_collection(
                collection.collection_id, CollectionState.PREPARING, message
            )
            result.error = message
            result.state = CollectionState.PREPARING
            return result

        if failed:
            log_mod.log(
                f"{len(failed)} 个分 P 未就绪，先投其余 {len(ready)} 个："
                + ", ".join(f"P{o.part_index}" for o in failed)
            )

        # ---- 投稿 ----
        store.advance_collection(
            collection.collection_id,
            CollectionState.READY,
            f"{len(ready)} 个分 P 全部就绪，准备投稿",
        )
        result.bvid = _publish_parts(
            config, profile, store, collection, playlist, ready, dry_run=dry_run
        )
        if dry_run:
            result.state = CollectionState.PUBLISHED
            return result

        collection = store.get_collection(collection.collection_id) or collection
        if config.auto_follow:
            result = _finish_published(
                config, profile, store, collection, playlist, outcomes=outcomes
            )
        else:
            result = _result_from_store(store, collection)
            result.playlist_title = playlist.title
        return result
    finally:
        if owns_store:
            store.close()


def _ensure_collection(
    store: Store, playlist: playlist_mod.Playlist
) -> Collection:
    """建集合并登记分 P，返回最新的集合记录。"""
    collection = store.create_collection(playlist.playlist_id, playlist.url)
    if playlist.title and collection.title != playlist.title:
        store.advance_collection(
            collection.collection_id,
            collection.state,
            "更新标题",
            title=playlist.title,
        )
    for entry in playlist.entries:
        store.create_part(
            playlist.playlist_id, entry.index, entry.video_id, entry.url
        )
    return store.get_collection(playlist.playlist_id) or collection


# ---------- 阶段一：准备各集 ----------


def _prepare_parts(
    config: Config,
    profile: DomainProfile,
    store: Store,
    playlist: playlist_mod.Playlist,
    *,
    jobs: int | None,
) -> list[PartOutcome]:
    """并行把每一集跑到 translated。返回按播放列表顺序排列的结果。"""
    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, jobs if jobs is not None else config.parallel_jobs)
    outcomes: dict[str, PartOutcome] = {}

    def work(entry: playlist_mod.PlaylistEntry) -> PartOutcome:
        log_mod.set_label(f"P{entry.index}")
        pipeline = Pipeline(config, profile, store=store)
        try:
            log_mod.log(f"准备 {entry.video_id} {entry.title}")
            _run_to_translated(pipeline, store, entry)
            job = store.get(entry.video_id)
            assert job is not None
            job_dir = config.job_dir(entry.video_id)
            meta = _read_meta(job_dir)
            return PartOutcome(
                video_id=entry.video_id,
                part_index=entry.index,
                title=_part_title(entry, job, job_dir),
                ok=True,
                job_dir=job_dir,
                video_path=Path(meta["video_path"]) if meta.get("video_path") else None,
            )
        except Exception as exc:  # noqa: BLE001 - 单集失败不影响其它集
            message = f"{type(exc).__name__}: {exc}"
            log_mod.log(f"P{entry.index} 失败：{message}")
            job = store.get(entry.video_id)
            if job is not None and job.state != State.FAILED:
                store.fail(entry.video_id, message)
            return PartOutcome(
                video_id=entry.video_id,
                part_index=entry.index,
                title=entry.part_title,
                ok=False,
                error=message,
            )
        finally:
            pipeline.close()

    if len(playlist.entries) == 1 or workers == 1:
        for entry in playlist.entries:
            outcomes[entry.video_id] = work(entry)
    else:
        log_mod.log(
            f"并行准备 {len(playlist.entries)} 个分 P，"
            f"并发 {min(workers, len(playlist.entries))}"
        )
        with ThreadPoolExecutor(
            max_workers=min(workers, len(playlist.entries))
        ) as pool:
            future_map = {pool.submit(work, e): e.video_id for e in playlist.entries}
            for future in future_map:
                outcomes[future_map[future]] = future.result()

    return [outcomes[e.video_id] for e in playlist.entries if e.video_id in outcomes]


def _run_to_translated(
    pipeline: Pipeline, store: Store, entry: playlist_mod.PlaylistEntry
) -> None:
    """把一集推到 translated，复用单视频流水线的各阶段。"""
    video_id = entry.video_id
    job = store.get(video_id)
    if job is None:
        raise PipelineError(f"分 P {video_id} 未登记")
    # 已翻译过的集直接跳过，重复跑播放列表不重下、不重译
    if job.state in (
        State.TRANSLATED,
        State.PUBLISHED,
        State.SUBTITLE_PUSHED,
        State.DONE,
    ):
        return

    steps: tuple[tuple[State, str], ...] = (
        (State.PENDING, "_stage_fetch"),
        (State.FETCHED, "_stage_subtitle"),
        (State.SUBTITLED, "_stage_translate"),
    )
    for state, method in steps:
        current = store.get(video_id)
        if current is None or current.state != state:
            continue
        getattr(pipeline, method)(current)


def _read_meta(job_dir: Path) -> dict:
    path = job_dir / "meta.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _part_title(entry: playlist_mod.PlaylistEntry, job: Job, job_dir: Path) -> str:
    """分 P 标题：只用中文标题，不拼序号。

    中文标题在翻译阶段写进 meta_zh.json，带【中英双字幕】前缀，这里剥掉——
    前缀是稿件级的，每集重复一遍没有意义。还没译完时退回英文原标题，
    保证标题不会空着。序号由 B 站分 P 列表自己显示，文件名里不再叠一层。
    """
    zh = str(_read_meta_zh(job_dir).get("title") or "")
    title = zh or job.title or entry.title
    prefix = "【中英双字幕】"
    if title.startswith(prefix):
        title = title[len(prefix) :].strip()
    return title.strip()


def _read_meta_zh(job_dir: Path | None) -> dict:
    if job_dir is None:
        return {}
    path = job_dir / "meta_zh.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


# ---------- 阶段二：投稿 ----------


def _publish_parts(
    config: Config,
    profile: DomainProfile,
    store: Store,
    collection: Collection,
    playlist: playlist_mod.Playlist,
    ready: list[PartOutcome],
    *,
    dry_run: bool,
) -> str:
    """把分 P 逐个投成一个多 P 稿件。

    **为什么不用一次上传全部**：16 个文件一次性交给 biliup，B 站会判定
    「上传视频过快」直接 601 拒掉，与文件大小无关（单个 24MB 也拦）。
    改成「先投第 1 P 建稿件，再逐个 append」，每步只有一个文件，
    实测单个 24MB 文件 4 秒过，不再触发限流。

    append 是「上传文件 → 取现有稿件 → 合并 videos → 重新提交」，所以每次
    都是一次完整的稿件编辑，必须串行，且每步之间留间隔。
    """
    video_paths: list[Path] = []
    for outcome in ready:
        if outcome.video_path is None or not outcome.video_path.exists():
            raise PipelineError(f"P{outcome.part_index} 缺少视频文件")
        video_paths.append(outcome.video_path)

    # 分 P 标题取自文件名，先造一批名字正确的链接
    stage_dir = config.job_dir(collection.collection_id) / "parts"
    staged = publish_mod.stage_parts(
        video_paths, [o.title for o in ready], stage_dir
    )

    # 稿件标题/简介沿用第一集的翻译结果，再标注共几 P
    first = ready[0]
    job_dir = config.job_dir(first.video_id)
    meta_zh = _read_meta_zh(job_dir)
    title = str(meta_zh.get("title") or collection.title or playlist.title)
    if len(ready) > 1:
        title = f"{title}（共 {len(ready)} P）"
    desc = str(meta_zh.get("desc") or "")
    desc += f"\n\n本稿件共 {len(ready)} P，来自 YouTube 播放列表：{playlist.url}"
    if playlist.uploader:
        desc += f"\n频道：{playlist.uploader}"

    cover_src = config.job_dir(first.video_id) / "cover.jpg"
    cover: Path | None = cover_src if cover_src.exists() else None
    if cover is None:
        cover = publish_mod.extract_cover(
            config,
            video_paths[0],
            config.job_dir(collection.collection_id) / "cover.jpg",
        )

    tags = meta_zh.get("tags") or profile.tags or config.tags
    tid = profile.tid or config.tid

    # ---- 第一步：投第 1 P，拿到 bvid ----
    already = store.collection_bvid(collection.collection_id)
    if already:
        # 上一轮已经建好稿件，从断点继续，不重投第 1 P
        bvid = already
        log_mod.log(f"  稿件已存在 {bvid}，从断点继续")
    else:
        log_mod.log(f"投稿第 1/{len(staged)} P（建立稿件）")
        bvid = publish_mod.upload(
            config,
            staged[0],
            title=title,
            desc=desc,
            cover=cover,
            source=playlist.url,
            tags=tags,
            tid=tid,
            dry_run=dry_run,
        )
        if dry_run:
            store.advance_collection(
                collection.collection_id, CollectionState.PUBLISHED, "dry-run"
            )
            return bvid
        store.advance_collection(
            collection.collection_id,
            CollectionState.PUBLISHED,
            f"已建稿件 {bvid}，1/{len(staged)} P",
            bvid=bvid,
        )
        store.advance(
            ready[0].video_id,
            State.PUBLISHED,
            f"稿件首 P（{bvid}）",
            bvid=bvid,
        )

    # ---- 第二步：逐个 append 其余分 P ----
    done = store.appended_parts(collection.collection_id)
    for index, (outcome, path) in enumerate(
        zip(ready, staged, strict=True), start=1
    ):
        if index == 1:
            continue  # 第 1 P 已经在建稿件时投过
        if outcome.video_id in done:
            log_mod.log(f"  P{index} 已追加过，跳过")
            store.advance(
                outcome.video_id, State.PUBLISHED, f"已追加到 {bvid}", bvid=bvid
            )
            continue
        log_mod.log(f"追加第 {index}/{len(staged)} P")
        publish_mod.append_parts(
            config,
            bvid,
            [path],
            title=title,
            desc=desc,
            tags=tags,
            tid=tid,
            source=playlist.url,
            cover=cover,
        )
        store.mark_appended(collection.collection_id, outcome.video_id)
        store.advance(
            outcome.video_id,
            State.PUBLISHED,
            f"已追加到 {bvid}",
            bvid=bvid,
        )
        if config.part_upload_interval:
            time.sleep(config.part_upload_interval)

    store.advance_collection(
        collection.collection_id,
        CollectionState.PUBLISHED,
        f"已投稿 {bvid}，{len(staged)} P",
        bvid=bvid,
    )
    return bvid


# ---------- 阶段三：审核与逐 P 推字幕 ----------


def _finish_published(
    config: Config,
    profile: DomainProfile,
    store: Store,
    collection: Collection,
    playlist: playlist_mod.Playlist,
    *,
    outcomes: list[PartOutcome] | None = None,
) -> CollectionResult:
    """已投稿的集合：等审核 → 按分 P 逐个推字幕 → 收尾。"""
    if not collection.bvid:
        result = _result_from_store(store, collection)
        result.playlist_title = playlist.title
        return result

    parts = store.parts(collection.collection_id)
    outcomes = outcomes or [
        PartOutcome(
            video_id=job.video_id,
            part_index=job.part_index or index,
            title=job.title or job.video_id,
            ok=job.state != State.FAILED,
            error=job.error,
        )
        for index, job in enumerate(parts, start=1)
    ]

    pending = [
        job
        for job in parts
        if job.state in (State.PUBLISHED, State.SUBTITLE_PUSHED)
    ]
    if not pending:
        store.advance_collection(
            collection.collection_id, CollectionState.DONE, "全部字幕已推送"
        )
        result = _result_from_store(store, collection)
        result.playlist_title = playlist.title
        return result

    pipeline = Pipeline(config, profile, store=store)
    try:
        anchor = store.get(pending[0].video_id)
        assert anchor is not None
        if not pipeline._await_review(anchor, wait=True):
            log_mod.log("审核未通过，稍后 `vtrans resume` 继续")
            result = _result_from_store(store, collection)
            result.playlist_title = playlist.title
            return result
    finally:
        pipeline.close()

    with BiliClient(config.cookie_path) as bili:
        bili.check_login()
        remote = bili.archive_parts(collection.bvid)
        if len(remote) < len(parts):
            raise PipelineError(
                f"稿件只有 {len(remote)} 个分 P，少于预期的 {len(parts)} 个"
            )
        for index, (aid, cid) in enumerate(remote, start=1):
            job = next((j for j in parts if j.part_index == index), None)
            if job is None or job.state not in (
                State.PUBLISHED,
                State.SUBTITLE_PUSHED,
            ):
                continue
            job_dir = config.job_dir(job.video_id)
            tracks = [
                (job_dir / "zh.srt", LAN_ZH),
                (job_dir / "en.srt", LAN_EN),
            ]
            missing = [str(p) for p, _ in tracks if not p.exists()]
            if missing:
                log_mod.log(f"P{index} 缺少字幕，跳过：{missing}")
                continue
            log_mod.log(f"P{index} 推送字幕（cid={cid}）")
            payload, part_aid, part_cid = bili.push_subtitles(
                collection.bvid, tracks, cid=cid
            )
            store.advance(
                job.video_id,
                State.DONE,
                "已推送字幕轨：" + ", ".join(t["lan"] for t in payload),
                aid=part_aid,
                cid=part_cid,
                bvid=collection.bvid,
            )

    store.advance_collection(
        collection.collection_id, CollectionState.DONE, "全部字幕已推送"
    )
    log_mod.log(f"集合完成：{collection.bvid}，共 {len(parts)} P")
    result = _result_from_store(store, collection)
    result.playlist_title = playlist.title
    return result


def _result_from_store(store: Store, collection: Collection) -> CollectionResult:
    # 调用方手里的 collection 可能是推进前的快照，状态一律以库里为准
    collection = store.get_collection(collection.collection_id) or collection
    parts = [
        PartOutcome(
            video_id=job.video_id,
            part_index=job.part_index or 0,
            title=job.title or job.video_id,
            ok=job.state != State.FAILED,
            error=job.error,
        )
        for job in store.parts(collection.collection_id)
    ]
    return CollectionResult(
        collection_id=collection.collection_id,
        playlist_title=collection.title or "",
        parts=parts,
        state=collection.state,
        bvid=collection.bvid,
        error=collection.error,
    )


# ---------- 续跑与重试 ----------


def resume_collections(
    config: Config,
    profile: DomainProfile | None = None,
    collection_ids: list[str] | None = None,
    *,
    wait: bool = False,
) -> list[CollectionResult]:
    """推进已投稿的集合：等审核 → 逐 P 推字幕。

    集合的推进必须走这里而不是 `runner.resume_many`：单个分 P 的 `resume`
    只会推自己那一个 cid，而集合要知道分 P 与 cid 的对应关系。
    """
    config.ensure_dirs()
    config.apply_gates()
    profile = profile or DomainProfile.default()

    store = Store(config.db_path)
    try:
        if collection_ids:
            collections = []
            for collection_id in collection_ids:
                found = store.get_collection(collection_id)
                if found is None:
                    raise PipelineError(f"集合不存在：{collection_id}")
                collections.append(found)
        else:
            collections = [
                c
                for c in store.list_collections()
                if c.state
                in (CollectionState.PUBLISHED, CollectionState.READY)
            ]

        results: list[CollectionResult] = []
        for collection in collections:
            try:
                results.append(
                    _resume_one(config, profile, store, collection, wait=wait)
                )
            except Exception as exc:  # noqa: BLE001 - 单个集合失败不影响其它
                message = f"{type(exc).__name__}: {exc}"
                store.fail_collection(collection.collection_id, message)
                results.append(
                    CollectionResult(
                        collection_id=collection.collection_id,
                        playlist_title=collection.title or "",
                        state=CollectionState.FAILED,
                        bvid=collection.bvid,
                        error=message,
                    )
                )
        return results
    finally:
        store.close()


def _resume_one(
    config: Config,
    profile: DomainProfile,
    store: Store,
    collection: Collection,
    *,
    wait: bool,
) -> CollectionResult:
    playlist = playlist_mod.Playlist(
        playlist_id=collection.collection_id,
        title=collection.title or "",
        uploader="",
        entries=[
            playlist_mod.PlaylistEntry(
                job.video_id, job.title or "", job.source_url, job.part_index or i
            )
            for i, job in enumerate(
                store.parts(collection.collection_id), start=1
            )
        ],
    )
    return _finish_published(config, profile, store, collection, playlist)


def retry_collection(store: Store, collection_id: str) -> CollectionState:
    """把集合回退到最早需要重做的阶段。

    有分 P 失败 → 回 preparing（只补失败的，已就绪的不会重做）；
    已投稿 → 不动，走 resume；
    其余 → 回 pending。
    """
    collection = store.get_collection(collection_id)
    if collection is None:
        raise PipelineError(f"集合不存在：{collection_id}")
    if collection.state == CollectionState.PUBLISHED:
        return collection.state

    parts = store.parts(collection_id)
    failed = [j for j in parts if j.state == State.FAILED]
    for job in failed:
        # 失败的子任务要放开，否则下一轮仍被判为失败而不再尝试
        store.advance(job.video_id, State.PENDING, "重试：重置分 P")
    target = (
        CollectionState.PREPARING if failed else CollectionState.PENDING
    )
    store.advance_collection(collection_id, target, f"手动重试（回退到 {target.value}）")
    return target


__all__ = [
    "CollectionResult",
    "PartOutcome",
    "resume_collections",
    "retry_collection",
    "run_collection",
]
