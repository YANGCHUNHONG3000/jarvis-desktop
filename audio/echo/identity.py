"""
identity.py — IdentityBackend

Step A 的默认 Backend：输入什么就原样返回什么（bit-identical）。

验证口径：
    IdentityBackend.process(mic, ref) == mic   （逐元素完全相等）

作用：
  - 作为 EchoProcessor Host 的默认注入 Backend，保证行为与 Step 3 identity 完全一致
    （行为零变化，向后兼容）。
  - 是"Host → Backend → 返回"调用链已真实工作的最小对照组：
    如果 IdentityBackend 输出与 mic 不完全相等，说明调用链断了。

不写 DSP、不调参数（Step A 红线）。
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from audio.echo.backend import BaseEchoBackend


class IdentityBackend(BaseEchoBackend):
    """Identity（透传）Backend：processed == mic（bit-identical）。"""

    name: str = "identity"

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        return mic
