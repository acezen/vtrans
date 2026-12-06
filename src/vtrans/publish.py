"""阶段四：ffprobe 校验 + biliup 投稿。

视频原样直传，不重编码、不烧字幕（字幕走 B 站字幕接口，见 bili.py）。

关于 biliup：旧仓库 biliup/biliup-rs 已归档（2025-11-30 停更），
现用 biliup/biliup（Rust + Tauri 架构，2026-12 仍活跃）。
已核对新 CLI 的 upload 参数：--copyright / --source / --tid / --cover /
--title / --desc / --tag 均保留，另有新增的 --tid_v2 / --chunk-size。
注意：新版 Studio 虽有 subtitle / open_subtitle 字段，但都是 clap(skip)，
CLI 无法上传字幕文件，字幕仍需走 bili.py 的接口链。
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import (
    MAX_BITRATE_BPS,
    MAX_DURATION_SECONDS,
    MAX_FILE_BYTES,
    Config,
)


class PublishError(RuntimeError):
    pass


_BVID = re.compile(r"BV[0-9A-Za-z]{10}")


@dataclass
class ProbeResult:
    size_bytes: int
    duration: float
    bit_rate: int
    width: int
    height: int
    codec: str
    pix_fmt: str


def probe(config: Config, video_path: Path) -> ProbeResult:
    result = subprocess.run(
        [
            config.ffprobe,
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PublishError(f"ffprobe 失败：{result.stderr.strip()[:400]}")
    data = json.loads(result.stdout)

    fmt = data.get("format") or {}
    video = next(
        (s for s in data.get("streams") or [] if s.get("codec_type") == "video"), None
    )
    if video is None:
        raise PublishError("文件里没有视频流")

    return ProbeResult(
        size_bytes=int(fmt.get("size") or 0),
        duration=float(fmt.get("duration") or 0.0),
        bit_rate=int(fmt.get("bit_rate") or 0),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        codec=str(video.get("codec_name") or ""),
        pix_fmt=str(video.get("pix_fmt") or ""),
    )


def validate(info: ProbeResult) -> list[str]:
    """返回警告列表；硬性超限直接抛错。"""
    if info.size_bytes > MAX_FILE_BYTES:
        raise PublishError(
            f"文件 {info.size_bytes / 1024**3:.2f}GB 超过 B 站 4GB 上限"
        )
    if info.duration >= MAX_DURATION_SECONDS:
        raise PublishError(f"时长 {info.duration / 3600:.2f}h 超过 B 站 5 小时上限")

    warnings = []
    if info.bit_rate > MAX_BITRATE_BPS:
        warnings.append(
            f"码率 {info.bit_rate / 1e6:.1f}Mbps 超过建议的 60Mbps，B 站转码可能失败"
        )
    if info.pix_fmt not in ("yuv420p", "yuvj420p"):
        warnings.append(f"像素格式 {info.pix_fmt} 非 yuv420p，可能转码异常")
    # B 站未在文档中明确支持 AV1/VP9 投稿，实测前先按风险提示
    if info.codec.lower() in ("av1", "vp9", "vp8"):
        warnings.append(
            f"视频编码为 {info.codec}，不在 B 站推荐编码（h264/hevc）之列，"
            "投稿可能被拒或转码异常；必要时先转成 h264"
        )
    return warnings


def extract_cover(config: Config, video_path: Path, out_path: Path, at: float = 5.0) -> Path:
    """抽一帧做封面，避免投稿因缺封面失败。"""
    result = subprocess.run(
        [
            config.ffprobe.replace("ffprobe", "ffmpeg"),
            "-y",
            "-ss",
            str(at),
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not out_path.exists():
        raise PublishError(f"抽帧失败：{result.stderr.strip()[-400:]}")
    return out_path


def preflight_cookie(config: Config) -> None:
    """投稿前校验 biliup 登录态，失败时给出可操作的提示。

    biliup 要求自己的 LoginInfo 结构，且 token_info.access_token 必须是
    手机端 OAuth 令牌——浏览器导出的 cookie 里没有，手工填占位值会让
    biliup 报 `credential validation failed with Bilibili code -400`。
    """
    path = config.biliup_cookie_path
    if not path.exists():
        raise PublishError(
            f"biliup 登录态不存在：{path}\n"
            f"请先运行 `biliup login` 扫码登录（cookie 会写到当前目录的 cookies.json，\n"
            f"再挪到 {path}，或用 VTRANS_BILIUP_COOKIE 指定路径）"
        )

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PublishError(f"登录态不是合法 JSON：{path}（{exc}）") from exc

    if not isinstance(data, dict) or "cookie_info" not in data:
        raise PublishError(
            f"{path} 不是 biliup 格式。\n"
            f"biliup 需要 {{cookie_info:{{cookies:[...]}}, sso:[], platform, token_info:{{...}}}}，\n"
            f"Cookie-Editor 导出的数组格式无法直接使用。"
        )

    token = (data.get("token_info") or {}).get("access_token") or ""
    if not token:
        raise PublishError(
            f"{path} 缺少 token_info.access_token。\n"
            f"这个令牌是手机端 OAuth 令牌，浏览器 cookie 里拿不到。\n"
            f"请运行 `biliup login` 扫码重新生成登录态。"
        )


def upload(
    config: Config,
    video_path: Path,
    *,
    title: str,
    desc: str,
    cover: Path | None = None,
    tags: str | None = None,
    tid: int | None = None,
    source: str = "",
    dry_run: bool = False,
) -> str:
    """调用 biliup 投稿，返回 bvid。"""
    preflight_cookie(config)

    if len(title) > 80:
        title = title[:77] + "..."

    cmd = [
        config.biliup,
        "-u",
        str(config.biliup_cookie_path),
        "upload",
        "--copyright",
        str(config.copyright),
        "--tid",
        str(tid if tid is not None else config.tid),
        "--title",
        title,
        "--desc",
        desc,
        "--tag",
        tags if tags is not None else config.tags,
    ]
    if source:
        cmd += ["--source", source]
    if cover is not None:
        cmd += ["--cover", str(cover)]
    cmd.append(str(video_path))

    if dry_run:
        return "DRY_RUN"

    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        raise PublishError(f"biliup 投稿失败：{combined.strip()[-800:]}")

    match = _BVID.search(combined)
    if match:
        return match.group(0)
    return _resolve_bvid_from_list(config, title, combined)


def _resolve_bvid_from_list(config: Config, title: str, upload_output: str) -> str:
    """stdout 里没解析到 bvid 时，回退用 `biliup list` 按标题匹配。

    list 的输出格式未在官方文档中固定，这里做保守匹配：
    优先找标题所在行的 bvid；匹配不到或存在歧义就报错，交人工核对。
    """
    result = subprocess.run(
        [config.biliup, "-u", str(config.biliup_cookie_path), "list"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PublishError(
            f"投稿成功但未解析到 bvid，且 `biliup list` 失败：{result.stderr.strip()[-400:]}"
        )

    lines = result.stdout.splitlines()
    probe = title[:20]
    hits = [line for line in lines if probe and probe in line]
    bvids = {m.group(0) for line in hits for m in [_BVID.search(line)] if m}
    if len(bvids) == 1:
        return bvids.pop()

    raise PublishError(
        "投稿成功但未解析到 bvid，请人工核对后用 `vtrans status` 确认。\n"
        f"投稿输出尾部：{upload_output.strip()[-400:]}\n"
        f"list 候选：{sorted(bvids) if bvids else '未按标题匹配到'}"
    )
