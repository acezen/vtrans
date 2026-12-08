"""并发闸门：给 B 站接口和 LLM 各自限流。

多个视频并行时，三段对外依赖的诉求完全不同：

- **下载**：可以放开，yt-dlp 各跑各的，互不相干；
- **LLM**：并发太高会撞 TPM/RPM 限流（表现为 429，虽有重试但整体更慢），
  默认只放 2 个请求；
- **B 站**：投稿、查审核、推字幕共用同一套登录态，并发请求基本等于找风控
  （实测几秒内连发几次就吃 412），默认串行。

闸门是模块级信号量，进程启动时由 runner 按 Config 配置一次。
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

_platform = threading.Semaphore(1)
_llm = threading.Semaphore(2)


def configure(*, platform: int | None = None, llm: int | None = None) -> None:
    """设置闸门尺寸。必须在启动工作线程之前调用。

    0 或负数按 1 处理：信号量为 0 会永久阻塞。
    """
    global _platform, _llm
    if platform is not None:
        _platform = threading.Semaphore(max(1, platform))
    if llm is not None:
        _llm = threading.Semaphore(max(1, llm))


@contextmanager
def platform() -> Iterator[None]:
    """占用一个 B 站接口名额。"""
    _platform.acquire()
    try:
        yield
    finally:
        _platform.release()


@contextmanager
def llm() -> Iterator[None]:
    """占用一个 LLM 请求名额。"""
    _llm.acquire()
    try:
        yield
    finally:
        _llm.release()
