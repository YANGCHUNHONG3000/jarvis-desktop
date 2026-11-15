"""
processor.py — EchoProcessor（Host）

EchoProcessor 是"frame 处理"的 Host：它持有并委托给一个注入的 EchoBackend，
自身不实现任何 DSP，也不关心 Backend 的具体算法。

用途（Step A）：
  1. 把 Step 3 写死的 identity 升级为可插拔 Backend Host。
  2. 默认注入 IdentityBackend → 行为与之前完全一致（bit-identical，零变化）。
  3. 可注入 TestBackend（半音量）等任意实现，验证调用链真实工作。
  4. 未来接 WebRTC AEC 时，只需新写一个 WebRTCBackend 注入，Host 与 streaming 均不动。

契约（继承 Step 3 frame contract，不改变 streaming）：
    process(mic: np.ndarray[len=480], reference: np.ndarray[len=480] | None)
        -> np.ndarray[len=480]

Host 不关心 DSP 实现：它只做两件事
  - 持有 backend
  - 把 (mic, reference) 转交给 backend.process() 并返回其结果
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from audio.echo.backend import EchoBackend
from audio.echo.identity import IdentityBackend


class EchoProcessor:
    """Echo 处理的 Host：委托注入的 Backend，自身不含 DSP 逻辑。"""

    def __init__(self, backend: Optional[EchoBackend] = None):
        # 默认 IdentityBackend：保证 Step 3 行为零变化（bit-identical）。
        self._backend: EchoBackend = backend if backend is not None else IdentityBackend()

    @property
    def backend(self) -> EchoBackend:
        """当前持有的 Backend（供可观测 / 测试断言注入是否正确）。"""
        return self._backend

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        """把 frame 交由注入的 Backend 处理并返回结果。

        Host 不判断 DSP 内容 —— 只是把 (mic, reference) 原样转交给 backend。
        """
        return self._backend.process(mic, reference)
