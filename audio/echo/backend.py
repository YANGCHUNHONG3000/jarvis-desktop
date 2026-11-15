"""
backend.py — Echo Backend Protocol

EchoProcessor（audio/echo/processor.py）是 Host，不关心 DSP 的具体实现。
它只认一个 Backend 接口：`process(mic_480, reference_480) -> processed_480`，
把"30ms mic 对 30ms reference"的 frame 级处理委托给注入的 Backend。

本文件定义该接口（Protocol + Base），并保持零 DSP 逻辑 —— 具体算法在
各 Backend 实现里（IdentityBackend / TestBackend / 未来的 WebRTCBackend）。

契约（与 Step 3 的 frame contract 完全一致，不改变 streaming）：
    process(mic: np.ndarray[len=480], reference: np.ndarray[len=480] | None)
        -> np.ndarray[len=480]

  - mic       : 16k 麦克风帧，shape=(480,)，float32
  - reference : 与 mic 对齐的播放参考帧，shape=(480,) 或 None（真 absent）
  - 返回      : 处理后的 480 样本帧

设计约束：
  - 不含任何队列/时间戳/PCMChunk/streaming 语义 —— 那是编排层（AudioPreprocessor）的事。
  - 不在 Backend 内做延迟对齐、增益调度、参数调优（Step A 红线：不写 DSP、不调参数）。
"""
from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

import numpy as np


@runtime_checkable
class EchoBackend(Protocol):
    """Echo 处理的 Backend 接口（结构化协议，可用 isinstance 检查）。"""

    #: 唯一帧处理入口：mic → processed（同一逻辑契约，Host 不关心实现）。
    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray: ...


class BaseEchoBackend:
    """共享基类（可选继承）：提供默认 process 兜底与文档位。

    不必强制继承 —— 只要实现了 process() 且断言 shape 契约即可被 Host 使用。
    继承本类仅为约定成俗的公共桩（name / 说明），并方便统一 isinstance 检查。
    """

    #: Backend 的名称（供日志 / 可观测 / 测试断言）。
    name: str = "base"

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        """子类必须实现：处理一帧 mic（可选 reference），返回等长结果。"""
        raise NotImplementedError
