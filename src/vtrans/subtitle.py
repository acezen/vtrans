"""字幕处理：YouTube json3 解析、去重合并、SRT 读写。

YouTube 自动字幕是逐行滚动的，同一句话会出现在多个 event 里，
必须先归并成完整句子，否则翻译出来全是重复片段。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

# 句末标点（英文）
_SENTENCE_END = re.compile(r"[.!?]['\"]?$")
# 中文断行优先位置
_ZH_BREAK = "，。！？；：、"


@dataclass
class Cue:
    start: float  # 秒
    end: float
    text: str

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def _join_segs(event: dict) -> str:
    """把一个 event 里的 segs 拼成文本，丢弃换行标记。"""
    parts = []
    for seg in event.get("segs") or []:
        utf8 = seg.get("utf8", "")
        if utf8 == "\n":
            continue
        parts.append(utf8)
    return "".join(parts).strip()


def parse_json3(path: Path) -> list[Cue]:
    """解析 YouTube json3 字幕，输出按时间排序的原始片段（未合并）。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    cues: list[Cue] = []
    for event in data.get("events") or []:
        if "segs" not in event:
            continue
        text = _join_segs(event)
        if not text:
            continue
        start = event.get("tStartMs", 0) / 1000.0
        duration = event.get("dDurationMs", 0) / 1000.0
        cues.append(Cue(start=start, end=start + duration, text=text))
    cues.sort(key=lambda c: c.start)
    return cues


def dedupe_rolling(cues: list[Cue]) -> list[Cue]:
    """消除滚动字幕的重复，还原成完整行。

    YouTube 自动字幕的每个片段包含"该行至今的完整文本"，例如：
        "welcome" → "welcome to" → "welcome to the show" → "welcome to the show."
    因此不能把片段当独立句子，必须累积到缓冲区：
      - 新片段是缓冲区的延伸（缓冲区是其前缀，或存在前后缀重叠）→ 只追加新增部分
      - 新片段已包含在缓冲区内 → 只延长结束时间
      - 两者无关 → 说明换行了，缓冲区落盘，重新开始
    """
    if not cues:
        return []

    out: list[Cue] = []
    buf: Cue | None = None

    for cue in cues:
        if buf is None:
            buf = Cue(cue.start, cue.end, cue.text)
            continue

        cur = cue.text
        if cur in buf.text:
            # 重复内容：只延长时间
            buf.end = max(buf.end, cue.end)
            continue

        if cur.startswith(buf.text):
            # 缓冲区是当前片段的前缀：追加新增部分
            buf.text = cur
            buf.end = cue.end
            continue

        overlap = _suffix_prefix_overlap(buf.text, cur)
        if overlap:
            buf.text = f"{buf.text}{cur[overlap:]}"
            buf.end = cue.end
            continue

        # 无关联 → 换行
        out.append(buf)
        buf = Cue(cue.start, cue.end, cur)

    if buf is not None:
        out.append(buf)
    return out


def _suffix_prefix_overlap(prev: str, cur: str, min_len: int = 3) -> int:
    """返回 prev 的后缀与 cur 的前缀的最长重叠长度。

    重叠必须落在词边界上，避免把单词切成两半。
    """
    max_len = min(len(prev), len(cur))
    for length in range(max_len, min_len - 1, -1):
        if prev.endswith(cur[:length]):
            if length < len(cur) and cur[length].isalnum() and prev[-1].isalnum():
                continue
            return length
    return 0


def merge_sentences(cues: list[Cue], max_chars: int = 84, max_duration: float = 7.0) -> list[Cue]:
    """把碎片合并成完整句子，单条不超过 max_chars / max_duration。"""
    merged: list[Cue] = []
    buf: Cue | None = None

    for cue in cues:
        if buf is None:
            buf = Cue(cue.start, cue.end, cue.text)
            continue

        would_exceed = (
            len(buf.text) + 1 + len(cue.text) > max_chars
            or cue.end - buf.start > max_duration
        )
        if would_exceed or _SENTENCE_END.search(buf.text):
            merged.append(buf)
            buf = Cue(cue.start, cue.end, cue.text)
        else:
            buf.text = f"{buf.text} {cue.text}".strip()
            buf.end = cue.end

    if buf is not None:
        merged.append(buf)

    # 修正时间轴：避免重叠，且保证最小显示时长
    for i, cue in enumerate(merged):
        if i + 1 < len(merged):
            cue.end = min(cue.end, merged[i + 1].start)
        cue.end = max(cue.end, cue.start + 0.2)
    return merged


def wrap_zh(text: str, max_chars: int = 24) -> str:
    """中文过长时折成两行，避免播放器里被截断。

    折行优先级：空格（译文里的语义分隔） > 中文标点 > 不切断英文/数字的硬折。
    两行长度尽量均衡，且都不超过 max_chars。
    """
    if len(text) <= max_chars:
        return text

    # 候选折点：空格与中文标点之后的位置
    candidates = [
        i + 1
        for i, ch in enumerate(text[:-1])
        if ch == " " or ch in _ZH_BREAK
    ]
    # 过滤掉会让某一行超长的位置
    candidates = [p for p in candidates if p <= max_chars and len(text) - p <= max_chars]

    if candidates:
        mid = len(text) / 2
        best = min(candidates, key=lambda p: abs(p - mid))
        left = text[:best].rstrip()
        right = text[best:].lstrip()
        return f"{left}\n{right}"

    # 无合适分隔点：找最接近中点、且不切断英文单词/数字的位置
    mid = len(text) // 2
    for offset in range(0, mid):
        for pos in (mid + offset, mid - offset):
            if pos <= 0 or pos >= len(text):
                continue
            left, right = text[pos - 1], text[pos]
            if left.isascii() and left.isalnum() and right.isascii() and right.isalnum():
                continue  # 会切断英文单词或数字
            return f"{text[:pos]}\n{text[pos:]}"
    return f"{text[:mid]}\n{text[mid:]}"


def _timestamp(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    hours, ms = divmod(ms, 3600_000)
    minutes, ms = divmod(ms, 60_000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def write_srt(cues: list[Cue], path: Path) -> None:
    lines = []
    for i, cue in enumerate(cues, start=1):
        lines.append(str(i))
        lines.append(f"{_timestamp(cue.start)} --> {_timestamp(cue.end)}")
        lines.append(cue.text)
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


_SRT_TIME = re.compile(
    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)"
)


def read_srt(path: Path) -> list[Cue]:
    raw = path.read_text(encoding="utf-8-sig")
    cues: list[Cue] = []
    for block in re.split(r"\n\s*\n", raw.strip()):
        rows = block.strip().splitlines()
        if len(rows) < 2:
            continue
        # 第一行可能是序号，也可能直接是时间轴
        if _SRT_TIME.search(rows[0]):
            time_idx, text_start = 0, 1
        elif len(rows) > 1 and _SRT_TIME.search(rows[1]):
            time_idx, text_start = 1, 2
        else:
            continue
        match = _SRT_TIME.search(rows[time_idx])
        if not match:
            continue
        g = [int(x) for x in match.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text = "\n".join(rows[text_start:]).strip()
        if text:
            cues.append(Cue(start, end, text))
    return cues


def build_english_srt(
    json3_path: Path, out_path: Path, max_end: float | None = None
) -> list[Cue]:
    """json3 → 去重 → 合并成句 → 写 SRT，返回最终 cue 列表。

    max_end 给定时把超出视频时长的字幕收回来，避免播放器在片尾显示越界字幕。
    """
    cues = parse_json3(json3_path)
    cues = dedupe_rolling(cues)
    cues = merge_sentences(cues)
    if max_end is not None:
        for cue in cues:
            if cue.start >= max_end:
                cue.start = max(0.0, max_end - 0.2)
            cue.end = min(cue.end, max_end)
        cues = [c for c in cues if c.end > c.start]
    write_srt(cues, out_path)
    return cues
