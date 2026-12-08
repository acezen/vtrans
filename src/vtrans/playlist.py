"""播放列表解析：把一个 list 地址展开成有序的视频列表。

只做「地址 → 视频清单」这一件事，不下载、不建任务。展开结果是投稿顺序，
**必须保持播放列表的原始顺序**——B 站分 P 的顺序就是这里给的顺序。

两种模式：
- 扁平枚举（默认）：`--flat-playlist` 只取 id 和标题，一个请求拿全，
  几秒内返回，不解析每个视频的完整元数据；
- 完整解析（`deep=True`）：逐个取真实 video_id 与标题，慢得多但更准。
  扁平枚举拿到的 id 对普通播放列表就是 video_id，通常够用。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from . import log as log_mod
from .config import Config


class PlaylistError(RuntimeError):
    pass


@dataclass
class PlaylistEntry:
    """播放列表里的一条。"""

    video_id: str
    title: str
    url: str
    index: int  # 在播放列表中的位置，从 1 开始

    @property
    def part_title(self) -> str:
        """分 P 标题：序号 + 标题。

        B 站分 P 标题由上传文件名决定（biliup 不传 title 字段），
        所以这里定下的名字会原样出现在分 P 列表里。
        """
        return f"P{self.index} {self.title}".strip()


@dataclass
class Playlist:
    playlist_id: str
    title: str
    uploader: str
    entries: list[PlaylistEntry]

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/playlist?list={self.playlist_id}"


def is_playlist_url(url: str) -> bool:
    """判断是否播放列表地址。

    只有带 `list=` 参数且不是单视频带列表（watch?v=...&list=...）时才算。
    后者用户通常想投那一个视频，按播放列表处理会意外投稿整个列表。
    """
    lowered = url.lower()
    if "list=" not in lowered:
        return False
    return "watch?" not in lowered and "/watch" not in lowered


def expand(config: Config, url: str, *, deep: bool = False) -> Playlist:
    """展开播放列表。`deep=True` 时逐个解析真实 video_id。"""
    cmd = [
        config.yt_dlp,
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--no-update",
    ]
    if deep:
        # 去掉 --flat-playlist 才会逐条解析；同时跳过下载
        cmd = [c for c in cmd if c != "--flat-playlist"]
        cmd.append("--skip-download")
    cmd.append(url)

    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise PlaylistError(f"无法解析播放列表：{_excerpt(result.stderr)}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PlaylistError(f"播放列表返回的不是 JSON：{exc}") from exc

    entries = data.get("entries")
    if not entries:
        raise PlaylistError(f"播放列表里没有视频：{url}")

    items: list[PlaylistEntry] = []
    for index, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            continue
        video_id = str(raw.get("id") or "").strip()
        if not video_id:
            continue
        # 私享/已删除的视频在扁平枚举里 id 仍在，但标题是 [Private video]
        title = str(raw.get("title") or "").strip()
        items.append(
            PlaylistEntry(
                video_id=video_id,
                title=title or video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                index=index,
            )
        )

    if not items:
        raise PlaylistError(f"播放列表里没有可用的视频：{url}")

    playlist = Playlist(
        playlist_id=str(data.get("id") or ""),
        title=str(data.get("title") or ""),
        uploader=str(data.get("uploader") or data.get("channel") or ""),
        entries=items,
    )
    log_mod.log(
        f"播放列表《{playlist.title or playlist.playlist_id}》"
        f"共 {len(items)} 个视频，作者 {playlist.uploader or '未知'}"
    )
    return playlist


def _excerpt(stderr: str) -> str:
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip().startswith("ERROR:")]
    if lines:
        return " ｜ ".join(lines[-3:])
    return stderr.strip()[-500:]


__all__ = [
    "Playlist",
    "PlaylistEntry",
    "PlaylistError",
    "expand",
    "is_playlist_url",
]
