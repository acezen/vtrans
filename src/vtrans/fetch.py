"""阶段一：yt-dlp 下载 1080p 视频与英文字幕。"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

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
        [config.yt_dlp, "--skip-download", "--print", "%(id)s", url],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise FetchError(f"yt-dlp 无法解析地址：{result.stderr.strip()[:400]}")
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
        "--format",
        fmt,
        "--merge-output-format",
        "mp4",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "en.*",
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
        raise FetchError(f"下载失败：{result.stderr.strip()[-800:]}")

    info_path = job_dir / f"{video_id}.info.json"
    if not info_path.exists():
        raise FetchError(f"缺少 info.json：{info_path}")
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


def _find_video(job_dir: Path, video_id: str) -> Path:
    for ext in ("mp4", "mkv", "webm", "mov"):
        candidate = job_dir / f"{video_id}.{ext}"
        if candidate.exists():
            return candidate
    raise FetchError(f"下载完成但找不到视频文件：{job_dir}")


def _find_subtitle(job_dir: Path, video_id: str) -> Path | None:
    candidates = sorted(job_dir.glob(f"{video_id}*.json3"))
    return candidates[0] if candidates else None
