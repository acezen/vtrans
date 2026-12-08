"""多视频并行编排。

单个视频的流水线本来就是「等网络」的活：下载等 YouTube、翻译等 LLM、
投稿后等审核。串行跑 N 个视频，绝大部分时间都在空转，所以这里把每个视频
丢进一个工作线程各跑各的。

并发不是无脑开大：

- 下载可以放开，yt-dlp 各跑各的；
- LLM 和 B 站接口有各自的闸门（见 `gate.py`），B 站默认串行，避免 412 风控；
- 状态表共用一个 SQLite 连接，写入串行化（见 `state.py`）。

每个工作线程持有自己的 `Pipeline` 实例，只有 `Store` 是共享的。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import fetch as fetch_mod
from . import log as log_mod
from .config import Config
from .domain import DomainProfile
from .pipeline import Pipeline, PipelineError
from .state import Job, State, Store


@dataclass
class JobResult:
    """一个视频跑完（或失败）的结论，用于最后汇总。"""

    video_id: str
    source_url: str
    state: State | None = None
    bvid: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """没有出错即算跑通。

        注意 dry-run 会停在 published（没有真投稿），那是预期结果，
        不能按 failed 算；所以这里只看 error，不看 state。
        """
        return self.error is None

    @property
    def done(self) -> bool:
        return self.error is None and self.state == State.DONE


def run_many(
    config: Config,
    profile: DomainProfile,
    urls: list[str],
    *,
    dry_run: bool = False,
    jobs: int | None = None,
) -> list[JobResult]:
    """并行跑多个视频，返回与 `urls` 一一对应的结果。

    单个视频失败不影响其它视频；失败原因写进状态表并反映在返回值里。
    """
    config.ensure_dirs()
    config.apply_gates()
    workers = max(1, jobs if jobs is not None else config.parallel_jobs)

    # 解析 video_id 也要打网络请求，一起并行做掉；解析失败只影响那一条
    resolved: list[tuple[str, str] | None] = [None] * len(urls)
    failures: dict[int, JobResult] = {}
    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(urls)))) as pool:
        future_map = {
            pool.submit(fetch_mod.resolve_video_id, config, url): (index, url)
            for index, url in enumerate(urls)
        }
        for future, (index, url) in future_map.items():
            try:
                resolved[index] = (future.result(), url)
            except Exception as exc:  # noqa: BLE001 - 单条解析失败不影响整批
                message = f"{type(exc).__name__}: {exc}"
                if len(urls) > 1:
                    log_mod.log(f"跳过 {url}：解析失败（{message}）")
                failures[index] = JobResult(
                    video_id="", source_url=url, state=State.FAILED, error=message
                )

    # 同一视频可能被传了两次（短链与完整地址各一份），按 video_id 去重，
    # 重复项直接复用已跑出的结果，不再重复投稿。
    unique: list[tuple[str, str]] = []
    seen: dict[str, str] = {}
    index_to_video: dict[int, str] = {}
    for index, item in enumerate(resolved):
        if item is None:
            continue
        video_id, url = item
        if video_id in seen:
            log_mod.log(f"跳过重复视频 {video_id}")
            index_to_video[index] = video_id
            continue
        seen[video_id] = url
        index_to_video[index] = video_id
        unique.append((video_id, url))

    by_video: dict[str, JobResult] = {}
    if unique:
        store = Store(config.db_path)
        try:
            # 只有一个视频时不加任务前缀，输出与串行时代逐字一致
            label = len(unique) > 1
            if len(unique) == 1 or workers == 1:
                for video_id, url in unique:
                    by_video[video_id] = _run_one(
                        config, profile, store, video_id, url, dry_run, label
                    )
            else:
                log_mod.log(
                    f"并行执行 {len(unique)} 个视频，并发 {min(workers, len(unique))}"
                )
                with ThreadPoolExecutor(max_workers=min(workers, len(unique))) as pool:
                    future_map = {
                        pool.submit(
                            _run_one,
                            config,
                            profile,
                            store,
                            video_id,
                            url,
                            dry_run,
                            label,
                        ): video_id
                        for video_id, url in unique
                    }
                    for future in future_map:
                        video_id = future_map[future]
                        by_video[video_id] = future.result()
        finally:
            store.close()

    # 按输入顺序还原，重复地址复用同一份结果
    results: list[JobResult] = []
    for index, url in enumerate(urls):
        if index in failures:
            results.append(failures[index])
            continue
        video_id = index_to_video.get(index)
        if video_id is None or video_id not in by_video:
            results.append(
                JobResult(video_id=video_id or "", source_url=url, error="任务未执行")
            )
            continue
        results.append(by_video[video_id])
    return results


def resume_many(
    config: Config,
    profile: DomainProfile | None = None,
    video_ids: list[str] | None = None,
    *,
    wait: bool = False,
    jobs: int | None = None,
) -> list[JobResult]:
    """并行推进已投稿的任务：等审核 → 推字幕。

    `video_ids` 为空时取所有停在 published / subtitle_pushed 的任务。
    审核轮询大部分时间在 sleep，并行盯比串行盯快得多；真正打 B 站的请求
    由闸门串行化，不会因此更容易吃风控。
    """
    config.ensure_dirs()
    config.apply_gates()
    workers = max(1, jobs if jobs is not None else config.parallel_jobs)

    store = Store(config.db_path)
    try:
        if video_ids:
            targets = []
            for video_id in video_ids:
                job = store.get(video_id)
                if job is None:
                    raise PipelineError(f"任务不存在：{video_id}")
                if job.collection_id:
                    # 分 P 不能单独推：其它分 P 会漏掉，且 cid 由集合统一分配
                    raise PipelineError(
                        f"{video_id} 是集合 {job.collection_id} 的分 P，"
                        f"请用 `vtrans resume {job.collection_id}` 推进整个集合"
                    )
                targets.append(job)
        else:
            # 集合的分 P 由 collection.resume_collections 统一推进：它要按分 P
            # 对 cid，单独推某一个分 P 会漏掉其它分 P，也可能推到错的 cid。
            targets = [
                j
                for j in store.list()
                if j.state in (State.PUBLISHED, State.SUBTITLE_PUSHED)
                and not j.collection_id
            ]
        if not targets:
            return []

        profile = profile or DomainProfile.default()
        label = len(targets) > 1

        def work(job: Job) -> JobResult:
            if label:
                log_mod.set_label(job.video_id)
            else:
                log_mod.set_label("")
            pipeline = Pipeline(config, profile, store=store)
            try:
                advanced = pipeline.resume(job.video_id, wait=wait)
                result = advanced[0] if advanced else job
                return _to_result(result, result.source_url)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
                message = f"{type(exc).__name__}: {exc}"
                log_mod.log(f"失败：{message}")
                current = store.get(job.video_id)
                if current is not None and current.state != State.FAILED:
                    store.fail(job.video_id, message)
                return JobResult(
                    video_id=job.video_id,
                    source_url=job.source_url,
                    state=State.FAILED,
                    bvid=job.bvid,
                    error=message,
                )
            finally:
                pipeline.close()

        if len(targets) == 1 or workers == 1:
            return [work(job) for job in targets]

        log_mod.log(f"并行推进 {len(targets)} 个任务，并发 {min(workers, len(targets))}")
        by_id: dict[str, JobResult] = {}
        with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
            future_map = {pool.submit(work, job): job.video_id for job in targets}
            for future in future_map:
                by_id[future_map[future]] = future.result()
        return [by_id[job.video_id] for job in targets]
    finally:
        store.close()


def _run_one(
    config: Config,
    profile: DomainProfile,
    store: Store,
    video_id: str,
    url: str,
    dry_run: bool,
    label: bool,
) -> JobResult:
    """在一个工作线程里跑完一个视频，异常收敛成 JobResult。"""
    # 单视频不加前缀；但必须显式清空——串行路径跑在主线程上，
    # 上一次多视频运行留下的前缀会跟着残留下来。
    log_mod.set_label(video_id if label else "")
    pipeline = Pipeline(config, profile, store=store)
    try:
        log_mod.log("开始")
        job = pipeline.run(url, dry_run=dry_run)
        log_mod.log(f"结束：{job.state}")
        return _to_result(job, url)
    except Exception as exc:  # noqa: BLE001 - 单条失败不能带崩整批
        message = f"{type(exc).__name__}: {exc}"
        log_mod.log(f"失败：{message}")
        # Pipeline.run 内部已记录失败；这里兜住 run 之外抛出的情况
        job = store.get(video_id)
        if job is not None and job.state != State.FAILED:
            store.fail(video_id, message)
        return JobResult(
            video_id=video_id,
            source_url=url,
            state=State.FAILED,
            bvid=job.bvid if job else None,
            error=message,
        )
    finally:
        pipeline.close()


def _to_result(job: Job, url: str) -> JobResult:
    return JobResult(
        video_id=job.video_id,
        source_url=url,
        state=job.state,
        bvid=job.bvid,
        error=job.error,
    )


__all__ = ["JobResult", "resume_many", "run_many"]
