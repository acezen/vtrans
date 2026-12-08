"""流水线编排：五个阶段 + 审核等待。

流程是异步闭环：投稿后必须等 B 站审核通过才能推字幕，
否则字幕不会生效（用 biliup 投稿的稿件尤其如此）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import fetch as fetch_mod
from . import log as log_mod
from . import publish as publish_mod
from . import subtitle as sub_mod
from .bili import STATE_PASSED, BiliClient, BiliError
from .config import LAN_EN, LAN_ZH, Config
from .domain import DomainProfile
from .state import Job, State, Store
from .translate import Translator


class PipelineError(RuntimeError):
    pass


class Pipeline:
    def __init__(
        self,
        config: Config,
        profile: DomainProfile | None = None,
        store: Store | None = None,
    ) -> None:
        self.config = config
        self.profile = profile or DomainProfile.default()
        config.ensure_dirs()
        # store 可外部注入：并行跑多个视频时共用一个连接，避免各自开连接
        # 撞 SQLite 的写锁。传进来时所有权也归外部，close 不关它。
        self._owns_store = store is None
        self.store = store or Store(config.db_path)

    def close(self) -> None:
        if self._owns_store:
            self.store.close()

    # ---------- 入口 ----------

    def run(self, url: str, dry_run: bool = False) -> Job:
        """跑到字幕生效为止：下载 → 字幕 → 翻译 → 投稿 → 等审核 → 推字幕。

        `VTRANS_AUTO_FOLLOW=0` 时投完稿就返回，后续靠 `vtrans resume` 推进。
        """
        video_id = fetch_mod.resolve_video_id(self.config, url)
        job = self.store.get(video_id) or self.store.create(video_id, url)
        if job.state == State.DONE:
            return job
        if job.state == State.PUBLISHED:
            # 上次投稿后就退出了，接着盯审核，不重复投稿
            if self.config.auto_follow and not dry_run:
                return self._follow(job, wait=True)
            return job
        if job.state == State.FAILED:
            raise PipelineError(
                f"任务 {video_id} 处于失败状态，先执行 `vtrans retry {video_id}` 重置"
            )

        # 每个阶段执行后状态会推进，**必须重新从库里读 job** 才能进入下一阶段。
        # 早期版本用 if 链判断同一个 job 对象，导致每次 run 只推进一个阶段。
        steps: tuple[tuple[State, str], ...] = (
            (State.PENDING, "_stage_fetch"),
            (State.FETCHED, "_stage_subtitle"),
            (State.SUBTITLED, "_stage_translate"),
            (State.TRANSLATED, "_stage_publish"),
        )
        try:
            for state, method in steps:
                current = self.store.get(video_id)
                if current is None or current.state != state:
                    continue
                job = current
                if method == "_stage_publish":
                    getattr(self, method)(job, dry_run=dry_run)
                else:
                    getattr(self, method)(job)
        except Exception as exc:  # noqa: BLE001 - 记录后由调用方决定是否重试
            self.store.fail(video_id, f"{type(exc).__name__}: {exc}")
            raise
        final = self.store.get(video_id) or job
        # 投稿后继续盯：审核 → 推字幕 → 等字幕生效。全程同一进程内轮询，
        # 不必靠人隔一段时间来敲一次 resume。
        if (
            self.config.auto_follow
            and not dry_run
            and final.state == State.PUBLISHED
        ):
            final = self._follow(final, wait=True)
        return final

    def _follow(self, job: Job, wait: bool = True) -> Job:
        """等稿件审核通过 → 推中英双轨字幕 → 结束。

        字幕推完即收工：平台侧字幕还要自己过一道审，各节点生效时间也不一致，
        在这里守着复查意义不大，反而拖住进程。
        wait=False 只探一次审核状态（`vtrans resume` 的默认行为）。
        """
        job = self.store.get(job.video_id) or job
        if job.state == State.SUBTITLE_PUSHED:
            # 老数据里可能停在「字幕已推、待复查」，复查这一步已取消，直接收尾
            self.store.advance(job.video_id, State.DONE, "字幕已推送")
            job = self.store.get(job.video_id) or job
        if job.state == State.PUBLISHED:
            if not self._await_review(job, wait=wait):
                return job
            self._stage_push_subtitle(job)
            job = self.store.get(job.video_id) or job
        return job

    def resume(self, video_id: str | None = None, wait: bool = False) -> list[Job]:
        """推进已投稿的任务：等审核 → 推中英双轨字幕 → 校验。

        wait=True 时按 review_poll_seconds 持续复查到完成为止。
        """
        targets = (
            [self.store.get(video_id)]
            if video_id
            else [
                j
                for j in self.store.list()
                if j.state in (State.PUBLISHED, State.SUBTITLE_PUSHED)
            ]
        )
        results = []
        for job in targets:
            if job is None:
                raise PipelineError(f"任务不存在：{video_id}")
            try:
                results.append(self._follow(job, wait=wait))
            except Exception as exc:  # noqa: BLE001
                self.store.fail(job.video_id, f"{type(exc).__name__}: {exc}")
                raise
        return results

    # ---------- 各阶段 ----------

    def _stage_fetch(self, job: Job) -> None:
        media = fetch_mod.download(self.config, job.source_url, job.video_id)
        if media.subtitle_path is None:
            raise PipelineError(
                "该视频没有英文字幕（人工或自动均无），无法翻译。"
                "可考虑接入 Whisper 语音识别作为兜底。"
            )
        meta = {
            **media.metadata,
            "description": media.description,
            "video_path": str(media.video_path),
            "subtitle_path": str(media.subtitle_path),
        }
        self._meta_path(job.video_id).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.store.advance(
            job.video_id, State.FETCHED, f"下载完成 {media.video_path.name}", title=media.title
        )

    def _stage_subtitle(self, job: Job) -> None:
        meta = self._meta(job.video_id)
        json3 = Path(meta["subtitle_path"])
        en_srt = self._job_dir(job.video_id) / "en.srt"
        duration = float(meta.get("duration") or 0.0) or None
        cues = sub_mod.build_english_srt(json3, en_srt, max_end=duration)
        if not cues:
            raise PipelineError("字幕解析后为空，检查 json3 内容")
        self.store.advance(job.video_id, State.SUBTITLED, f"英文字幕 {len(cues)} 条")

    def _stage_translate(self, job: Job) -> None:
        job_dir = self._job_dir(job.video_id)
        en_srt = job_dir / "en.srt"
        zh_srt = job_dir / "zh.srt"
        meta = self._meta(job.video_id)
        title = job.title or meta.get("title", "")
        channel = str(meta.get("uploader") or "")
        profile = self.profile

        cues = sub_mod.read_srt(en_srt)
        with Translator(self.config, profile) as translator:
            zh_cues = translator.translate_cues(cues, title=title)
            zh_title = translator.compose_title(title, channel)
            zh_desc = translator.compose_desc(
                title=title,
                raw_desc=str(meta.get("description", "")),
                source_url=job.source_url,
                channel=channel,
            )

        sub_mod.write_srt(zh_cues, zh_srt)
        (job_dir / "meta_zh.json").write_text(
            json.dumps(
                {"title": zh_title, "desc": zh_desc, "tags": profile.tags},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.store.advance(
            job.video_id, State.TRANSLATED, f"中文字幕 {len(zh_cues)} 条", title=zh_title
        )

    def _stage_publish(self, job: Job, dry_run: bool = False) -> None:
        job_dir = self._job_dir(job.video_id)
        meta = self._meta(job.video_id)
        meta_zh = json.loads((job_dir / "meta_zh.json").read_text(encoding="utf-8"))
        video_path = Path(meta["video_path"])

        info = publish_mod.probe(self.config, video_path)
        warnings = publish_mod.validate(info)
        for warning in warnings:
            log_mod.log(f"  ⚠️ {warning}")

        cover = job_dir / "cover.jpg"
        if not cover.exists():
            publish_mod.extract_cover(self.config, video_path, cover)

        bvid = publish_mod.upload(
            self.config,
            video_path,
            title=meta_zh["title"] or job.title or "未命名",
            desc=meta_zh["desc"],
            cover=cover,
            source=job.source_url,
            # 标签优先用翻译阶段写入的，其次领域档案，最后全局配置
            tags=meta_zh.get("tags") or self.profile.tags or self.config.tags,
            tid=self.profile.tid or self.config.tid,
            dry_run=dry_run,
        )
        if dry_run:
            log_mod.log(f"  [dry-run] 跳过真实投稿，标题：{meta_zh['title']}")
            self.store.advance(job.video_id, State.PUBLISHED, "dry-run")
            return

        self.store.advance(
            job.video_id,
            State.PUBLISHED,
            f"已投稿 {bvid}（{info.width}x{info.height} {info.codec}）",
            bvid=bvid,
        )
        log_mod.log(f"  已投稿 {bvid}，等待审核通过后再推送字幕")

    def _review_status(self, job: Job) -> tuple[bool, str]:
        """(是否通过, 状态文案)。创作中心接口吃 412 时退回公开接口。

        公开接口只给数值 state（0 = 开放浏览），够判断是否放行。
        """
        assert job.bvid, "任务缺少 bvid"
        with BiliClient(self.config.cookie_path) as bili:
            try:
                state, desc = bili.review_state(job.bvid)
            except BiliError:
                data = bili.public_view(job.bvid)
                state = data.get("state")
                desc = f"公开接口 state={state}"
        if state is None:
            return False, desc
        return state == STATE_PASSED, desc

    def _await_review(self, job: Job, wait: bool) -> bool:
        """检查审核状态。wait=True 时轮询到通过或超时。"""
        deadline = time.monotonic() + self.config.review_timeout_seconds
        while True:
            try:
                passed, desc = self._review_status(job)
            except Exception as exc:  # noqa: BLE001 - 风控/网络抖动不该判任务失败
                passed, desc = False, f"查询失败：{type(exc).__name__}"
            name = job.bvid or job.video_id
            if passed:
                log_mod.log(f"  {name} 审核已通过（{desc}）")
                return True
            if not wait or time.monotonic() > deadline:
                log_mod.log(f"  {name} 审核未通过（{desc}），稍后再试")
                return False
            log_mod.log(
                f"  {name} 审核中（{desc}），"
                f"{self.config.review_poll_seconds}s 后重试"
            )
            time.sleep(self.config.review_poll_seconds)

    def _stage_push_subtitle(self, job: Job) -> None:
        """推送中英双轨字幕，一次 preSave 绑定两条轨。

        多 P 稿件里每个分 P 是独立的字幕载体，`job.cid` 指出这集是哪个分 P；
        单 P 任务 cid 为空，由客户端取第一个分 P。
        """
        assert job.bvid, "任务缺少 bvid"
        job_dir = self._job_dir(job.video_id)
        tracks = [
            (job_dir / "zh.srt", LAN_ZH),
            (job_dir / "en.srt", LAN_EN),
        ]
        missing = [str(p) for p, _ in tracks if not p.exists()]
        if missing:
            raise PipelineError(f"缺少字幕文件：{missing}")

        with BiliClient(self.config.cookie_path) as bili:
            bili.check_login()
            payload, aid, cid = bili.push_subtitles(job.bvid, tracks, cid=job.cid)
        self.store.advance(
            job.video_id,
            State.DONE,
            "已推送字幕轨：" + ", ".join(t["lan"] for t in payload),
            aid=aid,
            cid=cid,
        )

    # ---------- 辅助 ----------

    def _job_dir(self, video_id: str) -> Path:
        return self.config.job_dir(video_id)

    def _meta_path(self, video_id: str) -> Path:
        return self._job_dir(video_id) / "meta.json"

    def _meta(self, video_id: str) -> dict:
        path = self._meta_path(video_id)
        if not path.exists():
            raise PipelineError(f"缺少 meta.json：{path}")
        return json.loads(path.read_text(encoding="utf-8"))


__all__ = ["Pipeline", "PipelineError", "BiliError"]
