"""并发友好的日志输出。

多个视频并行时，各线程的 print 会交织成一段认不出是谁的乱码。这里给每行
输出加一个任务前缀：单任务运行时前缀为空，输出与串行时代逐字一致。

前缀存在 contextvars 里，天然按线程隔离——工作线程里 set_label 只影响
自己这一条流水线，不会串到别的任务上。
"""

from __future__ import annotations

import contextvars
import threading

_label: contextvars.ContextVar[str] = contextvars.ContextVar("vtrans_label", default="")
_lock = threading.Lock()


def set_label(label: str) -> None:
    """设置当前线程的任务前缀；空串表示不加前缀。"""
    _label.set(label)


def log(message: object = "") -> None:
    """线程安全地打印一行，自动带上当前线程的任务前缀。"""
    text = str(message)
    label = _label.get()
    if label:
        text = f"[{label}] {text}" if text else f"[{label}]"
    with _lock:
        print(text, flush=True)
