"""阶段一：yt-dlp 下载 1080p 视频与英文字幕。"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import gate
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
         "--print", "%(id)s", *config.yt_cookie_args(), url],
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
    """下载 1080p mp4 + 英文 json3 字幕 + info.json。

    分两步走，**先视频后字幕**：

    1. 视频 + 元数据。这一步不碰字幕，所以不会被 timedtext 限流拖累；
    2. 字幕，单独请求，串行 + 间隔（见 `gate.subtitles`）。

    为什么要拆：yt-dlp 默认把字幕放在视频之前抓，一条字幕轨 429 就整单失败，
    连视频都不下。实测 3 路并发跑 16 集，一半因为字幕 429 而连视频都没拿到，
    等于白跑。拆开之后字幕失败只影响字幕，视频还能保住，重试也便宜得多。
    """
    job_dir = config.job_dir(video_id)
    _download_video(config, url, video_id, job_dir)
    _download_subtitles(config, url, video_id, job_dir)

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


def _format_selector(config: Config) -> str:
    """画质与编码选择。

    同分辨率下 yt-dlp 默认把 AV1 排在 H.264 前面（AV1 码率低、体积小），
    但 B 站不推荐 AV1，且低码率画质差。因此显式把 avc1 提到最前。
    """
    h = config.max_height
    return (
        f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]"
        f"/bv*[height<={h}][vcodec^=hev1]+ba[ext=m4a]"
        f"/bv*[height<={h}][ext=mp4]+ba[ext=m4a]"
        f"/b[height<={h}][ext=mp4]"
    )


def _download_video(
    config: Config, url: str, video_id: str, job_dir: Path
) -> None:
    """只下视频与元数据，完全不碰字幕。"""
    if _has_video(job_dir, video_id) and (
        job_dir / f"{video_id}.info.json"
    ).exists():
        log_mod.log("  视频已存在，跳过下载")
        return

    cmd = [
        config.yt_dlp,
        "--no-playlist",
        # 版本检查只是提示，真跑起来会刷 6 行警告、把真正的错误挤到视野外
        "--no-update",
        "--format",
        _format_selector(config),
        "--merge-output-format",
        "mp4",
        "--write-info-json",
        "--no-overwrites",
        "--retries",
        "3",
        "--fragment-retries",
        "3",
        "--output",
        str(job_dir / "%(id)s.%(ext)s"),
        *config.yt_cookie_args(),
        url,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise FetchError(f"下载失败：{_error_excerpt(result.stderr)}")
    _find_video(job_dir, video_id)


# 字幕语言候选，按优先级。每个候选**单独请求**——一次请求多条轨会让每条轨
# 各发一次 timedtext，请求数翻几倍，429 概率同步翻倍。实测 `en` 间歇性 429
# 而 `en-orig` 正常，两者内容是同一份英文，所以按顺序试、拿到就停。
SUB_LANG_CANDIDATES = ("en", "en-orig", "en-US", "en-GB")


# 字幕重试轮次与每轮之间的等待。429 是限流，等够自然会放开；轮次之间拉长
# 是为了跨过 YouTube 的限流窗口，而不是在同一次请求里死磕。
SUB_ROUNDS = 3
SUB_ROUND_SLEEP = 30.0


def _download_subtitles(
    config: Config, url: str, video_id: str, job_dir: Path
) -> None:
    """单独抓英文字幕。失败只影响字幕，视频已经在盘上了。

    逐个语言试，拿到一份就停。这样每次只发一次 timedtext 请求，比一次请求
    4 条轨的 429 概率低得多，而且 `en` 挂了还有 `en-orig` 顶上。

    整轮都失败时等一会儿再来一轮：429 是限流窗口，跨过去就能拿到。
    """
    if _find_subtitle(job_dir, video_id):
        log_mod.log("  英文字幕已存在，跳过")
        return

    errors: list[str] = []
    for round_index in range(SUB_ROUNDS):
        if round_index:
            log_mod.log(
                f"  字幕限流，{SUB_ROUND_SLEEP:.0f}s 后重试"
                f"（第 {round_index + 1}/{SUB_ROUNDS} 轮）"
            )
            time.sleep(SUB_ROUND_SLEEP)
        for lang in SUB_LANG_CANDIDATES:
            with gate.subtitles():
                result = subprocess.run(
                    [
                        config.yt_dlp,
                        "--no-playlist",
                        "--no-update",
                        "--skip-download",
                        "--write-subs",
                        "--write-auto-subs",
                        "--sub-langs",
                        lang,
                        "--sub-format",
                        "json3",
                        "--no-overwrites",
                        # 单条轨内部也重试几次，短退避即可——真正的保护是外面的间隔
                        "--retries",
                        "3",
                        "--retry-sleep",
                        "exp=5:60",
                        "--output",
                        str(job_dir / "%(id)s.%(ext)s"),
                        *config.yt_cookie_args(),
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            if _find_subtitle(job_dir, video_id):
                log_mod.log(f"  英文字幕已取到（{lang}）")
                return
            if result.returncode != 0:
                errors.append(f"{lang}: {_error_excerpt(result.stderr)}")

    raise FetchError(
        "字幕下载失败：" + (" ｜ ".join(errors[-2:]) if errors else "所有候选语言都没拿到")
        + "（视频已下载完成，重试只会重新抓字幕）"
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
