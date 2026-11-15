"""
ringbuffer.py — §12 RingBuffer

用 deque(maxlen) 实现，线程安全（外层调用方负责锁）。
Frame 带 sequence（§12 修改版）。
禁止直接 clear()，必须 trim(before_timestamp)（Invariant #7）。
"""
from collections import deque
from typing import Optional
from dataclasses import dataclass, field

from utils.payloads import Frame


class RingBuffer:
    """§12 环形缓冲区"""

    def __init__(self, maxlen: int = 800):
        self._buf: deque[Frame] = deque(maxlen=maxlen)
        self._maxlen = maxlen

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def __len__(self) -> int:
        return len(self._buf)

    def append(self, frame: Frame):
        """追加一帧"""
        self._buf.append(frame)

    def snapshot(self, start: int = 0, end: Optional[int] = None) -> list[Frame]:
        """返回 [start, end) 区间帧的拷贝"""
        buf = list(self._buf)
        if start >= len(buf):
            return []
        return buf[start:end]

    def trim(self, before_timestamp: float):
        """§10 / §12：删除 timestamp < before_timestamp 的所有帧。
        绝不调用 clear()（Invariant #7）。
        仅用于播放结束后删除回声音频。
        """
        while self._buf and self._buf[0].timestamp < before_timestamp:
            self._buf.popleft()

    def clear_before(self, timestamp: float):
        """等价于 trim - 语义别名"""
        self.trim(before_timestamp=timestamp)

    def clear(self):
        """保留方法但标记为废弃（Invariant #7 禁止直接调用）。
        仅在 SHUTDOWN 时可调用。
        """
        self._buf.clear()

    @property
    def earliest(self) -> Optional[Frame]:
        """最早帧"""
        return self._buf[0] if self._buf else None

    @property
    def latest(self) -> Optional[Frame]:
        """最新帧"""
        return self._buf[-1] if self._buf else None

    def __repr__(self) -> str:
        return f"RingBuffer({len(self._buf)}/{self._maxlen})"
