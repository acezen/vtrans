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
from .state import State

app = typer.Typer(help="YouTube 视频下载、字幕翻译、B 站自动投稿", no_args_is_help=True)


def _config(home: Path | None) -> Config:
    return Config(home=home) if home else Config()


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
) -> None:
    """下载 → 规整字幕 → 翻译 → 投稿 → 盯审核推字幕（可用 VTRANS_AUTO_FOLLOW=0 关掉）。

    传多个地址时并行跑，各任务互不影响；单个视频失败不会中断其它视频。
    传播放列表地址时默认每集单独投稿，加 `--multi-part` 则合成一个多 P 稿件。
    """
    config = _config(home)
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
            _run_collection(config, domain, url, dry_run=dry_run, jobs=jobs or None)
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
) -> None:
    """把一个播放列表投成一个多 P 稿件，并打印分 P 汇总。"""
    try:
        result = collection.run_collection(
            config, domain, url, dry_run=dry_run, jobs=jobs
        )
    except (PipelineError, playlist_mod.PlaylistError) as exc:
        typer.echo(f"播放列表处理失败：{exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo("")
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
    if result.error:
        typer.echo(f"集合状态：{result.state}  {result.error}", err=True)
        raise typer.Exit(1)

    failed = result.failed_parts
    if failed:
        typer.echo("")
        typer.echo("以下分 P 未投进本稿件，修复后可用 append 追加：")
        for part in failed:
            typer.echo(f"  P{part.part_index} {part.video_id}")
        raise typer.Exit(1)

    if result.state == State.PUBLISHED:
        typer.echo("审核未通过，稍后执行 `vtrans resume` 继续推送字幕")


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
) -> None:
    """等审核通过后推送中英双轨字幕；推送完成即结束。"""
    config = _config(home)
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
    """查看所有任务状态。"""
    pipeline = Pipeline(_config(home))
    try:
        jobs = pipeline.store.list()
        if not jobs:
            typer.echo("暂无任务")
            return
        for job in jobs:
            line = f"{job.video_id}  {job.state:<16}"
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
    """查看单个任务的状态变更记录。"""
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
    """把失败任务回退到最早缺失的阶段，不重复已完成的工作。"""
    pipeline = Pipeline(_config(home))
    try:
        job = pipeline.store.get(video_id)
        if job is None:
            typer.echo(f"任务不存在：{video_id}", err=True)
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
