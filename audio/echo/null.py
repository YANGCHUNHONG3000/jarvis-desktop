"""
null.py — NullBackend

全零 Backend：processed = zeros(480)。
与 Identity（透传 mic）、Test（半音量）都不同的确定性 Path。

用途：
  - 验证"Host → Backend → 返回"链路在"reference=None / AEC-off"路径下的行为。
  - 作为一个可互换的对照 Backend：在 Replay 中，跑同一份数据时，
    NullBackend 与 Identity/WebRTC 的差异能定位"reference 路径是否被正确旁路"。
  - 回归防线：若有人改坏 reference=None 路径，Null/Identity/WebRTC 的对照立刻暴露。

不涉及 DSP、不调参数 —— 确定性的全零输出，专用于路径验证与回归。
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from audio.echo.backend import BaseEchoBackend


class NullBackend(BaseEchoBackend):
    """全零 Backend：processed = zeros(shape_of_mic)。

    用于验证 AEC-off / reference=None 路径确定性工作，并可与其他 Backend 横向对照。
    """

    name: str = "null"

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        return np.zeros_like(mic)
