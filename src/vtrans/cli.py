"""命令行入口。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import typer

from .config import Config
from .domain import DomainProfile
from .pipeline import Pipeline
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
    url: str = typer.Argument(..., help="YouTube 视频地址"),
    home: Path = typer.Option(None, help="工作目录，默认当前目录"),
    dry_run: bool = typer.Option(False, "--dry-run", help="走到投稿前，不实际上传"),
    profile: Path = typer.Option(
        None, "--profile", help="领域档案 JSON，默认用内置攀岩档案"
    ),
) -> None:
    """下载 → 规整字幕 → 翻译 → 投稿 → 盯审核推字幕（可用 VTRANS_AUTO_FOLLOW=0 关掉）。"""
    pipeline = Pipeline(_config(home), _profile(profile))
    try:
        job = pipeline.run(url, dry_run=dry_run)
        typer.echo(f"\n任务 {job.video_id} 当前状态：{job.state}")
        if job.bvid:
            typer.echo(f"稿件：https://www.bilibili.com/video/{job.bvid}")
        if job.state == State.PUBLISHED:
            typer.echo("审核未通过，稍后执行 `vtrans resume --wait` 继续推送字幕")
        elif job.state == State.SUBTITLE_PUSHED:
            typer.echo("字幕已提交、平台审核中，稍后执行 `vtrans resume` 复查")
    finally:
        pipeline.close()


@app.command()
def resume(
    video_id: str = typer.Argument(None, help="指定视频 ID；省略则处理所有待审核任务"),
    home: Path = typer.Option(None, help="工作目录"),
    wait: bool = typer.Option(False, "--wait", help="轮询等待审核通过，而不是只检查一次"),
) -> None:
    """等审核通过后推送中英双轨字幕并校验。"""
    pipeline = Pipeline(_config(home))
    try:
        for job in pipeline.resume(video_id, wait=wait):
            typer.echo(f"{job.video_id}: {job.state}")
    finally:
        pipeline.close()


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
