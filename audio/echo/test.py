"""
test.py — TestBackend

半音量 Backend：processed = mic * 0.5。

用途：验证"Host → Backend → 返回"整条调用链真实工作，且差异一耳朵就能听出来：
  - 不减半：听不到变化 → 说明链路没走通（仍 identity）。
  - 全静音（×0）：可能被当成"没收到 mic"的误判。
  - 半音量：既保留语音可辨性，又能确认 Backend 实际被调用、确实改写了样本。

不涉及 DSP、不调参数 —— 只是用一个确定性的标量变换证明注入与分发有效。
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from audio.echo.backend import BaseEchoBackend


class TestBackend(BaseEchoBackend):
    """半音量 Backend：processed = mic * 0.5（验证调用链的可见差异实现）。"""

    name: str = "test"

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        return mic * 0.5
