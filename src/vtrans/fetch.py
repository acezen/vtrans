"""阶段一：yt-dlp 下载 1080p 视频与英文字幕。"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import log as log_mod
from .config import Config


class FetchError(RuntimeError):
    pass


@dataclass
class Media:
    video_id: str
    video_path: Path
    subtitle_path: Path | None
    info_path: Path
    title: str
    description: str
    uploader: str
    duration: float

    @property
    def metadata(self) -> dict:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "uploader": self.uploader,
            "duration": self.duration,
        }


_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def resolve_video_id(config: Config, url: str) -> str:
    """先用 yt-dlp 拿真实 video_id，作为任务主键。

    直接传 11 位 video_id 时跳过 yt-dlp：断网、代理坏掉时仍能续跑
    已完成下载的任务，不必为一个已知的 ID 去请求 YouTube。
    """
    if _VIDEO_ID.match(url.strip()):
        return url.strip()
    result = subprocess.run(
        [config.yt_dlp, "--no-playlist", "--no-update", "--skip-download",
         "--print", "%(id)s", url],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise FetchError(f"yt-dlp 无法解析地址：{_error_excerpt(result.stderr)}")
    video_id = result.stdout.strip().splitlines()[-1].strip() if result.stdout.strip() else ""
    if not _VIDEO_ID.match(video_id):
        raise FetchError(f"拿到的 video_id 不合法：{video_id!r}")
    return video_id


def download(config: Config, url: str, video_id: str) -> Media:
    """下载 1080p mp4 + 英文 json3 字幕 + info.json。"""
    job_dir = config.job_dir(video_id)
    template = str(job_dir / "%(id)s.%(ext)s")

    # 优先人工字幕，其次自动字幕；json3 便于后续去重合并
    #
    # 格式选择注意：同分辨率下 yt-dlp 默认会把 AV1 排在 H.264 前面
    # （AV1 码率低、体积小），但 B 站不推荐 AV1，且低码率画质差。
    # 因此显式把 avc1 提到最前，其次 hevc，最后才回落到其它编码。
    h = config.max_height
    fmt = (
        f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]"
        f"/bv*[height<={h}][vcodec^=hev1]+ba[ext=m4a]"
        f"/bv*[height<={h}][ext=mp4]+ba[ext=m4a]"
        f"/b[height<={h}][ext=mp4]"
    )
    cmd = [
        config.yt_dlp,
        "--no-playlist",
        # 版本检查只是提示，真跑起来会刷 6 行警告、把真正的错误挤到视野外
        "--no-update",
        "--format",
        fmt,
        "--merge-output-format",
        "mp4",
        "--write-subs",
        "--write-auto-subs",
        # 必须用显式列表。`en.*` 在这里是正则而非通配，`.` 匹配任意字符，
        # 会把 `en-fr`/`en-de` 这类**自动翻译轨**一并拖下来：每条轨单独发一次
        # timedtext 请求，请求数翻倍就容易被 YouTube 限流（实测 en-fr 报 429，
        # 而真正要用的 en 早就下完了）。
        "--sub-langs",
        "en,en-orig,en-US,en-GB",
        "--sub-format",
        "json3",
        "--write-info-json",
        "--no-overwrites",
        "--retries",
        "3",
        "--fragment-retries",
        "3",
        "--output",
        template,
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        # yt-dlp 对「任一字幕轨失败」也返回非 0，哪怕视频和需要的那条字幕
        # 已经完整落盘。先看产物是否齐备，缺了才算真失败，否则继续走流程。
        if not (_has_video(job_dir, video_id) and _find_subtitle(job_dir, video_id)):
            raise FetchError(f"下载失败：{_error_excerpt(result.stderr)}")
        log_mod.log(
            "  yt-dlp 报了非致命错误（部分字幕轨失败），视频与英文字幕已就绪，继续"
        )

    info_path = job_dir / f"{video_id}.info.json"
    if not info_path.exists():
        # 字幕轨报错时 yt-dlp 会在写元数据之前中断，落盘只剩视频和字幕。
        # 少一次元数据请求就能齐活，比整单重下 100+ MB 划算得多。
        _refill_info_json(config, url, info_path)
    info = json.loads(info_path.read_text(encoding="utf-8"))

    video_path = _find_video(job_dir, video_id)
    subtitle_path = _find_subtitle(job_dir, video_id)

    return Media(
        video_id=video_id,
        video_path=video_path,
        subtitle_path=subtitle_path,
        info_path=info_path,
        title=str(info.get("title") or ""),
        description=str(info.get("description") or ""),
        uploader=str(info.get("uploader") or ""),
        duration=float(info.get("duration") or 0.0),
    )


def _refill_info_json(config: Config, url: str, info_path: Path) -> None:
    """只取元数据，补上 yt-dlp 中断时没写成的 info.json。"""
    result = subprocess.run(
        [
            config.yt_dlp,
            "--no-playlist",
            "--no-update",
            "--skip-download",
            "--dump-single-json",
            url,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise FetchError(f"缺少元数据且补取失败：{_error_excerpt(result.stderr)}")
    info_path.write_text(result.stdout.strip() + "\n", encoding="utf-8")


def _error_excerpt(stderr: str) -> str:
    """只抛出真正有用的错误行。

    整段 stderr 动辄上千行，先前的做法是取尾部 800 字符，结果真正的
    `ERROR:` 常被一堆 WARNING 冲掉。这里优先摘 ERROR 行，没有再退回尾部。
    """
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip().startswith("ERROR:")]
    if lines:
        return " ｜ ".join(lines[-3:])
    return stderr.strip()[-500:]


def _has_video(job_dir: Path, video_id: str) -> bool:
    try:
        _find_video(job_dir, video_id)
    except FetchError:
        return False
    return True


def _find_video(job_dir: Path, video_id: str) -> Path:
    for ext in ("mp4", "mkv", "webm", "mov"):
        candidate = job_dir / f"{video_id}.{ext}"
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
    raise FetchError(f"下载完成但找不到视频文件：{job_dir}")


def _find_subtitle(job_dir: Path, video_id: str) -> Path | None:
    """挑一份可用的英文字幕。

    优先精确的 `en`（人工轨优先于自动轨，也最稳定），其次 `en-orig` /
    `en-US` 等变体。yt-dlp 失败中断时可能留下 0 字节的占位文件，一并排除。
    """
    candidates = [
        p for p in job_dir.glob(f"{video_id}.en*.json3") if p.stat().st_size > 0
    ]
    for path in candidates:
        if path.name == f"{video_id}.en.json3":
            return path
    return sorted(candidates)[0] if candidates else None
