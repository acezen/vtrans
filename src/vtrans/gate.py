"""并发闸门：给 B 站接口和 LLM 各自限流。

多个视频并行时，三段对外依赖的诉求完全不同：

- **下载**：可以放开，yt-dlp 各跑各的，互不相干；
- **LLM**：并发太高会撞 TPM/RPM 限流（表现为 429，虽有重试但整体更慢），
  默认只放 2 个请求；
- **B 站**：投稿、查审核、推字幕共用同一套登录态，并发请求基本等于找风控
  （实测几秒内连发几次就吃 412），默认串行；
- **YouTube 字幕**：timedtext 接口比视频下载敏感得多。实测 3 路并发抓 16 集的
  字幕，一半直接 429。这里额外串行化，并在每次请求之间留间隔。

闸门是模块级信号量，进程启动时由 runner 按 Config 配置一次。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

_platform = threading.Semaphore(1)
_llm = threading.Semaphore(2)
_subtitles = threading.Semaphore(1)

# 字幕请求之间的最小间隔（秒）。YouTube 的 timedtext 对短时间内的连续请求
# 很敏感，串行之外再留一点间隔，实测能显著减少 429。
_subtitle_interval = 2.0
_subtitle_lock = threading.Lock()
_last_subtitle_at = 0.0


def configure(
    *,
    platform: int | None = None,
    llm: int | None = None,
    subtitles: int | None = None,
    subtitle_interval: float | None = None,
) -> None:
    """设置闸门尺寸。必须在启动工作线程之前调用。

    0 或负数按 1 处理：信号量为 0 会永久阻塞。
    """
    global _platform, _llm, _subtitles, _subtitle_interval
    if platform is not None:
        _platform = threading.Semaphore(max(1, platform))
    if llm is not None:
        _llm = threading.Semaphore(max(1, llm))
    if subtitles is not None:
        _subtitles = threading.Semaphore(max(1, subtitles))
    if subtitle_interval is not None:
        _subtitle_interval = max(0.0, subtitle_interval)


@contextmanager
def platform() -> Iterator[None]:
    """占用一个 B 站接口名额。"""
    _platform.acquire()
    try:
        yield
    finally:
        _platform.release()


@contextmanager
def subtitles() -> Iterator[None]:
    """占用 YouTube 字幕下载名额，并保证两次请求之间有间隔。

    间隔是按「上一次真正发起请求的时间」算的，不是按进入顺序——排队等锁的
    线程拿到锁后仍然要等够间隔，否则多个线程会挤在一起连发。
    """
    global _last_subtitle_at
    _subtitles.acquire()
    try:
        with _subtitle_lock:
            now = time.monotonic()
            wait = _last_subtitle_at + _subtitle_interval - now
        if wait > 0:
            time.sleep(wait)
        yield
    finally:
        with _subtitle_lock:
            _last_subtitle_at = time.monotonic()
        _subtitles.release()


@contextmanager
def llm() -> Iterator[None]:
    """占用一个 LLM 请求名额。"""
    _llm.acquire()
    try:
        yield
    finally:
        _llm.release()
