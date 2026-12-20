"""命令行入口。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import typer

from . import collection
from . import playlist as playlist_mod
from . import runner
from .config import Config
from .domain import DomainProfile
from .pipeline import Pipeline, PipelineError
from .state import CollectionState, State

app = typer.Typer(help="YouTube 视频下载、字幕翻译、B 站自动投稿", no_args_is_help=True)


def _config(
    home: Path | None,
    *,
    llm_provider: str | None = None,
    llm_base: str | None = None,
    llm_model: str | None = None,
) -> Config:
    kwargs: dict = {}
    if home is not None:
        kwargs["home"] = home
    if llm_provider is not None:
        provider = llm_provider.strip().lower()
        if provider not in ("cloud", "local"):
            raise typer.BadParameter("--llm 只支持 cloud 或 local")
        kwargs["llm_provider"] = provider
    if llm_base is not None:
        kwargs["llm_base"] = llm_base
    if llm_model is not None:
        kwargs["llm_model"] = llm_model
    try:
        return Config(**kwargs)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _llm_provider_option(llm: str | None, local_llm: bool) -> str | None:
    """合并 --llm 与 --local-llm 两个选项。"""
    if local_llm:
        if llm is not None and llm.strip().lower() != "local":
            raise typer.BadParameter("--local-llm 与 --llm cloud 不能同时使用")
        return "local"
    return llm


def _profile(path: Path | None) -> DomainProfile:
    """加载领域档案；不给路径就用内置的攀岩档案。"""
    if path is None:
        return DomainProfile.default()
    if not path.exists():
        raise typer.BadParameter(f"领域档案不存在：{path}")
    return DomainProfile.from_json(path)


@app.command()
def run(
    urls: list[str] = typer.Argument(..., help="YouTube 视频地址，可传多个并行处理"),
    home: Path = typer.Option(None, help="工作目录，默认当前目录"),
    dry_run: bool = typer.Option(False, "--dry-run", help="走到投稿前，不实际上传"),
    profile: Path = typer.Option(
        None, "--profile", help="领域档案 JSON，默认用内置攀岩档案"
    ),
    jobs: int = typer.Option(
        0, "--jobs", "-j", help="并发数，默认取 VTRANS_JOBS（3）；1 表示串行"
    ),
    multi_part: bool = typer.Option(
        False,
        "--multi-part",
        help="播放列表投成一个多 P 稿件；不加则每集单独投稿",
    ),
    allow_partial: bool = typer.Option(
        False,
        "--allow-partial",
        help="多 P 模式下允许用已就绪的分 P 先投，不等全部就绪",
    ),
    llm: str = typer.Option(
        None,
        "--llm",
        help="翻译模型来源：cloud（默认，云端 API）或 local（本地 OpenAI 兼容服务）",
    ),
    local_llm: bool = typer.Option(
        False,
        "--local-llm",
        help="等价于 --llm local，启用本地模型翻译",
    ),
    llm_base: str = typer.Option(
        None, "--llm-base", help="临时覆盖 VTRANS_LLM_BASE"
    ),
    llm_model: str = typer.Option(
        None, "--llm-model", help="临时覆盖 VTRANS_LLM_MODEL"
    ),
) -> None:
    """下载 → 规整字幕 → 翻译 → 投稿 → 盯审核推字幕（可用 VTRANS_AUTO_FOLLOW=0 关掉）。

    传多个地址时并行跑，各任务互不影响；单个视频失败不会中断其它视频。
    传播放列表地址时默认每集单独投稿，加 `--multi-part` 则合成一个多 P 稿件。
    """
    config = _config(
        home,
        llm_provider=_llm_provider_option(llm, local_llm),
        llm_base=llm_base,
        llm_model=llm_model,
    )
    domain = _profile(profile)

    # 播放列表地址单独处理：展开成有序的分 P 清单
    playlist_urls = [u for u in urls if playlist_mod.is_playlist_url(u)]
    plain_urls = [u for u in urls if u not in playlist_urls]

    if playlist_urls and plain_urls:
        typer.echo(
            "播放列表地址不能和单个视频地址混着传，请分开执行", err=True
        )
        raise typer.Exit(1)

    if playlist_urls:
        url = playlist_urls[0]
        if not multi_part:
            # 不加 --multi-part 时按普通多视频处理：展开后各投各的
            expanded = playlist_mod.expand(config, url)
            typer.echo(
                f"播放列表共 {len(expanded.entries)} 个视频，"
                f"每集单独投稿（加 --multi-part 可合成一个多 P 稿件）"
            )
            urls = [e.url for e in expanded.entries]
        else:
            _run_collection(
                config,
                domain,
                url,
                dry_run=dry_run,
                jobs=jobs or None,
                require_all=not allow_partial,
            )
            return

    results = runner.run_many(
        config, domain, urls, dry_run=dry_run, jobs=jobs or None
    )

    if len(urls) == 1 and len(results) == 1:
        # 单视频保持原样输出，脚本里已有的解析不受影响
        result = results[0]
        if result.error:
            typer.echo(f"任务失败：{result.error}", err=True)
            raise typer.Exit(1)
        typer.echo(f"\n任务 {result.video_id} 当前状态：{result.state}")
        if result.bvid:
            typer.echo(f"稿件：https://www.bilibili.com/video/{result.bvid}")
        if result.state == State.PUBLISHED:
            typer.echo("稿件审核未通过，稍后执行 `vtrans resume --wait` 继续推送字幕")
        return

    _print_summary(results, dry_run=dry_run)
    if any(result.error for result in results):
        raise typer.Exit(1)


def _run_collection(
    config: Config,
    domain: DomainProfile,
    url: str,
    *,
    dry_run: bool,
    jobs: int | None,
    require_all: bool = True,
) -> None:
    """把一个播放列表投成一个多 P 稿件，并打印分 P 汇总。"""
    try:
        result = collection.run_collection(
            config,
            domain,
            url,
            dry_run=dry_run,
            jobs=jobs,
            require_all=require_all,
        )
    except (PipelineError, playlist_mod.PlaylistError) as exc:
        typer.echo(f"播放列表处理失败：{exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo("")
    typer.echo(f"任务 {result.collection_id}  {result.state}")
    typer.echo(f"播放列表《{result.playlist_title}》共 {len(result.parts)} P")
    for part in result.parts:
        if part.ok:
            typer.echo(f"  ✓ P{part.part_index} {part.title}")
        else:
            typer.echo(
                f"  ✗ P{part.part_index} {part.title}  {part.error}", err=True
            )

    if result.bvid:
        typer.echo(f"\n稿件：https://www.bilibili.com/video/{result.bvid}")

    # 准备阶段没齐：这是预期内的暂停，不是错误，提示怎么续跑
    if result.state == CollectionState.PREPARING and result.failed_parts:
        typer.echo("")
        typer.echo("已暂停投稿：等所有分 P 就绪才一次性投放。")
        typer.echo("修好后重跑同一命令即可，已完成的分 P 不会重做：")
        typer.echo(f"  vtrans run {url} --multi-part")
        raise typer.Exit(1)

    if result.error:
        typer.echo(f"集合状态：{result.state}  {result.error}", err=True)
        raise typer.Exit(1)

    if result.state == CollectionState.PUBLISHED:
        typer.echo(
            f"审核未通过，稍后执行 `vtrans resume {result.collection_id}` 继续推送字幕"
        )


def _print_summary(results: list[runner.JobResult], dry_run: bool = False) -> None:
    """多视频的汇总表：一眼看出哪些成了、哪些失败、失败在哪。"""
    ok = [r for r in results if r.ok]
    typer.echo("")
    typer.echo(f"共 {len(results)} 个视频：成功 {len(ok)}，失败 {len(results) - len(ok)}")
    for result in results:
        name = result.video_id or result.source_url
        if result.error:
            typer.echo(f"  ✗ {name}  {result.error}", err=True)
            continue
        line = f"  ✓ {name}  {result.state}"
        if result.bvid:
            line += f"  https://www.bilibili.com/video/{result.bvid}"
        typer.echo(line)
    # dry-run 本来就停在 published，不需要提示补推字幕
    pending = (
        []
        if dry_run
        else [r for r in results if r.state == State.PUBLISHED and not r.error]
    )
    if pending:
        typer.echo("")
        typer.echo("以下稿件审核未通过，稍后执行 `vtrans resume --wait` 继续推送字幕：")
        for result in pending:
            typer.echo(f"  {result.video_id}")


@app.command()
def resume(
    video_ids: list[str] = typer.Argument(None, help="指定视频 ID；省略则处理所有待审核任务"),
    home: Path = typer.Option(None, help="工作目录"),
    wait: bool = typer.Option(False, "--wait", help="轮询等待审核通过，而不是只检查一次"),
    jobs: int = typer.Option(
        0, "--jobs", "-j", help="并发数，默认取 VTRANS_JOBS（3）；1 表示串行"
    ),
    llm: str = typer.Option(
        None,
        "--llm",
        help="翻译模型来源：cloud（默认，云端 API）或 local（本地 OpenAI 兼容服务）",
    ),
    local_llm: bool = typer.Option(
        False,
        "--local-llm",
        help="等价于 --llm local，启用本地模型翻译",
    ),
) -> None:
    """等审核通过后推送中英双轨字幕；推送完成即结束。"""
    config = _config(home, llm_provider=_llm_provider_option(llm, local_llm))
    had_error = False

    # 多 P 集合与普通任务分开推进：集合要按分 P 对 cid，单任务做不到
    try:
        collections = collection.resume_collections(
            config, None, video_ids or None, wait=wait
        )
    except PipelineError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    for item in collections:
        line = f"{item.collection_id}: {item.state}"
        if item.bvid:
            line += f"  https://www.bilibili.com/video/{item.bvid}"
        if item.error:
            line += f"  [错误] {item.error}"
            had_error = True
        typer.echo(line)

    try:
        results = runner.resume_many(
            config, None, video_ids or None, wait=wait, jobs=jobs or None
        )
    except PipelineError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    if not results and not collections:
        typer.echo("没有待审核的任务")
        return
    for result in results:
        line = f"{result.video_id}: {result.state}"
        if result.error:
            line += f"  [错误] {result.error}"
            had_error = True
        typer.echo(line)
    if had_error:
        raise typer.Exit(1)


@app.command()
def status(home: Path = typer.Option(None, help="工作目录")) -> None:
    """查看所有任务状态。一个播放列表算一个任务，只占一行。"""
    pipeline = Pipeline(_config(home))
    try:
        collections = pipeline.store.list_collections()
        jobs = pipeline.store.list()
        if not jobs and not collections:
            typer.echo("暂无任务")
            return

        if collections:
            typer.echo("播放列表任务（多 P）：")
            for item in collections:
                line = f"  {item.collection_id}  {item.state:<16}"
                if item.progress:
                    line += f"  {item.progress:<7}"
                if item.bvid:
                    line += f"  {item.bvid}"
                if item.title:
                    line += f"  {item.title}"
                if item.error:
                    line += f"  [错误] {item.error}"
                typer.echo(line)
            typer.echo("")

        singles = [j for j in jobs if not j.collection_id]
        if singles:
            typer.echo("单视频任务：")
            for job in singles:
                line = f"  {job.video_id}  {job.state:<16}"
                if job.bvid:
                    line += f"  {job.bvid}"
                if job.title:
                    line += f"  {job.title}"
                if job.error:
                    line += f"  [错误] {job.error}"
                typer.echo(line)
    finally:
        pipeline.close()


@app.command()
def log(
    video_id: str = typer.Argument(..., help="视频 ID"),
    home: Path = typer.Option(None, help="工作目录"),
) -> None:
    """查看单个任务的变更记录。传集合 ID 看整组，传 video_id 看某一集。"""
    pipeline = Pipeline(_config(home))
    try:
        for row in pipeline.store.events(video_id):
            typer.echo(f"{row['created_at']}  {row['state']:<16} {row['note'] or ''}")
    finally:
        pipeline.close()


@app.command()
def retry(
    video_id: str = typer.Argument(..., help="视频 ID"),
    home: Path = typer.Option(None, help="工作目录"),
) -> None:
    """把失败任务回退到最早缺失的阶段，不重复已完成的工作。

    也接受播放列表 ID：只重置失败的分 P，已就绪的不会重做。
    """
    pipeline = Pipeline(_config(home))
    try:
        if pipeline.store.get_collection(video_id) is not None:
            try:
                target = collection.retry_collection(pipeline.store, video_id)
            except PipelineError as exc:
                typer.echo(str(exc), err=True)
                raise typer.Exit(1) from exc
            typer.echo(
                f"集合 {video_id} 已回退到 {target.value}，"
                f"执行 `vtrans run <playlist-url> --multi-part` 继续"
            )
            return

        job = pipeline.store.get(video_id)
        if job is None:
            typer.echo(f"任务不存在：{video_id}", err=True)
            raise typer.Exit(1)
        if job.collection_id:
            typer.echo(
                f"{video_id} 是集合 {job.collection_id} 的分 P，"
                f"请对集合执行 retry",
                err=True,
            )
            raise typer.Exit(1)
        target = _earliest_missing_stage(pipeline, video_id)
        pipeline.store.advance(video_id, target, f"手动重试（回退到 {target.value}）")
        typer.echo(f"{video_id} 已回退到 {target.value}，执行 `vtrans run <url>` 继续")
    finally:
        pipeline.close()


def _earliest_missing_stage(pipeline: Pipeline, video_id: str) -> State:
    """检查磁盘产物，判断应该从哪个阶段重跑。

    避免 retry 一律回到 pending 导致重新下载几百 MB 视频。
    """
    job_dir = pipeline.config.job_dir(video_id)
    if not (job_dir / f"{video_id}.mp4").exists():
        return State.PENDING
    if not (job_dir / "en.srt").exists():
        return State.FETCHED
    if not (job_dir / "zh.srt").exists() or not (job_dir / "meta_zh.json").exists():
        return State.SUBTITLED
    return State.TRANSLATED


@app.command()
def login(home: Path = typer.Option(None, help="工作目录")) -> None:
    """扫码登录 B 站，登录态存到固定路径。"""
    config = _config(home)
    config.cookie_path.parent.mkdir(parents=True, exist_ok=True)
    typer.echo(f"登录态将保存到：{config.cookie_path}")
    typer.echo("请用 B 站 App 扫描终端里的二维码并确认登录")
    # 必须带 -u 固定路径，否则 cookie 会落到当前目录
    subprocess.run(
        [config.biliup, "-u", str(config.cookie_path), "login"], check=False
    )


@app.command()
def check(home: Path = typer.Option(None, help="工作目录")) -> None:
    """检查 B 站登录态是否有效。"""
    from .bili import BiliClient, BiliError

    config = _config(home)
    try:
        with BiliClient(config.cookie_path) as bili:
            data = bili.check_login()
            typer.echo(f"登录有效：{data.get('uname')}（mid={data.get('mid')}）")
    except BiliError as exc:
        typer.echo(f"登录态检查失败：{exc}", err=True)
        raise typer.Exit(1) from exc


if __name__ == "__main__":
    app()
