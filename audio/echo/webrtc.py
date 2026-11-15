"""
webrtc.py — WebRTCBackend（Step B2.3：Library Integration）

本文件是 Step B2.3 的唯一产出。目标（作者拍板）：

> 让 WebRTCBackend 真正调用第三方库，并且对整个 Jarvis 来说，
> 它仍然只是一个 EchoBackend。

关键边界（作者 B2.3 四条红线）：
  1. 第三方 API 不得泄漏出本文件：EchoCanceller / AudioProcessor /
     stream_delay_ms / reset() 这些名字必须死在 Backend 内部。
  2. dtype 不得传播出 Backend：Host 永远不知道 int16 / float32。
  3. 不调任何 AEC 参数（含 delay）：一律用库默认值，
     不研究哪个 delay 更好（那是 Step C 的事）。
  4. 完成后立即停止，不进入 Step C。

生命周期沿用 STEP-B-DESIGN §2：construct -> lazy init（首次 process 前，
失败不 raise，走 Identity）-> process 每帧（单实例跨帧复用，保住 AEC 状态）
-> destroy 显式释放。

命名原则（作者拍板）：Backend 是实现，不是能力。
  - WebRTCBackend（实现）/ IdentityBackend / TestBackend / (未来) SpeexBackend
  - 避免 AECBackend 这类"以能力命名"的名字。

probe 事实（B2.2，LIBRARY-PROBE.md）：
  - 状态机式：构造后直接 process(near, far) 即工作。
  - 有跨帧状态：单实例必须跨帧复用（每帧新建会丢 AEC 收敛）。
  - far 是 AEC 的必需输入（AEC on 时 None -> ValueError）；
    far=None 合法路径 = 关 AEC（AEC off 时 None 合法，走 NS/AGC）。
  - near/far 必须同 dtype（int16 或 float32 均可）-> 在 Backend 内统一。
  - 帧长 480 @48k 精确匹配 capture，零填充零截断。
"""
from __future__ import annotations

import logging
from typing import Optional

import numpy as np

from audio.echo.backend import BaseEchoBackend

logger = logging.getLogger(__name__)

# 依赖 import 放进 try：若库缺失/导入失败，Backend 降级 Identity 继续跑（不 raise）。
try:
    from pywebrtc_audio import AudioProcessor as _WebRTCAudioProcessor
    _LIB_AVAILABLE = True
except Exception:  # pragma: no cover - 库缺失时走降级路径
    _WebRTCAudioProcessor = None
    _LIB_AVAILABLE = False


class WebRTCBackend(BaseEchoBackend):
    """WebRTC 回声消除 Backend（Step B2.3 已接真实库）。

    对 Jarvis 而言它只是一个 EchoBackend：process(mic[int16 480],
    reference[float32 480]|None) -> int16 480。所有第三方 API、dtype、
    AEC 参数全部死在内部，不向外泄漏。

    - reference 存在 -> 用 AEC-on 处理器（far 必需，做回声消除）。
    - reference 为 None -> 用 AEC-off 处理器（far=None 合法，走 NS 等）。
    两者都用默认参数（不调 delay / aggressiveness，红线 3）。
    构造失败/库缺失 -> log.warning + 返回 mic（Identity 降级，绝不 raise）。
    """

    name: str = "webrtc"

    def __init__(self, sample_rate: int = 16000) -> None:
        # 契约要求 16k（capture SAMPLE_RATE=16000, FRAME_SIZE=480 = 30ms@16k）。
        # 这是结构性参数（必须与 capture/preprocessor 匹配），非 AEC 调参。
        # B2.3 初版误写 48000 → 修正为 16000（生产链路是 16k，非 48k）。
        self._sample_rate = sample_rate
        # 懒初始化：aec 处理器（reference 存在时）与 no-aec 处理器（reference=None 时）。
        # 均在同一实例上跨帧复用，保住各自的跨帧状态。
        self._proc_aec = None
        self._proc_noaec = None
        self._degraded = False  # 库不可用时置 True，之后走 Identity
        # RI-002 Exp7 诊断：最近一帧的 speech_probability(DTD/near-activity 代理)。
        # 只读观测，不改 DSP。B2.3 红线(第三方 API 不出本文件)遵守：只暴露 float。
        self._last_speech_probability = None

    # -- 内部：懒创建（首次 process 前），失败降级不 raise ---------------
    def _ensure(self, use_aec: bool):
        if not _LIB_AVAILABLE or self._degraded:
            return
        if use_aec and self._proc_aec is None:
            try:
                self._proc_aec = _WebRTCAudioProcessor(
                    sample_rate=self._sample_rate,
                    echo_cancellation=True,   # AEC 必需（结构性，非调参）
                    noise_suppression=True,   # 库默认能力，保持默认档位（不调）
                )
            except Exception as e:
                logger.warning("WebRTCBackend: AEC 处理器初始化失败，降级 Identity: %s", e)
                self._degraded = True
        elif not use_aec and self._proc_noaec is None:
            try:
                self._proc_noaec = _WebRTCAudioProcessor(
                    sample_rate=self._sample_rate,
                    echo_cancellation=False,  # far=None 合法路径（AEC off）
                    noise_suppression=True,
                )
            except Exception as e:
                logger.warning("WebRTCBackend: 无参考处理器初始化失败，降级 Identity: %s", e)
                self._degraded = True

    # -- EchoBackend 契约 -------------------------------------------------
    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        """mic:int16[480], reference:float32[480]|None -> int16[480]。

        所有 dtype 转换都在 Backend 内部；第三方 API 不离开本文件。
        """
        # 契约是 1-D (480,)。真实 sounddevice 回调会给 (480,1)（单声道带 channel 维）。
        # 形状归一必须发生在任何降级/Identity 返回之前，否则库缺失或运行时降级时
        # 会把 (480,1) 泄漏给下游，违反 EchoBackend 契约。
        near_flat = mic.reshape(-1) if mic.ndim > 1 else np.asarray(mic)
        near_flat = near_flat.astype(np.int16, copy=False)

        # 库不可用或已降级：仍按 Backend 契约返回 int16[480]，绝不 raise。
        if self._degraded or not _LIB_AVAILABLE:
            return near_flat

        use_aec = reference is not None
        self._ensure(use_aec)
        if self._degraded:
            return near_flat
        proc = self._proc_aec if use_aec else self._proc_noaec

        try:
            if use_aec:
                # reference(float32) 需与 mic(int16) 同 dtype -> 转 int16（dtype 不出 Backend）。
                # 修复 (C1.2b): 之前 reference.astype(np.int16) 对 float32[-1,1] 直接截断不缩放
                # (int16(-0.5)->0, int16(0.9)->0) => render 只含 {-1,0,1}, 幅度全丢 => AEC
                # 拿不到可用 far-end reference => 无法消除回声。改用 scale 后转 int16 保持幅度。
                ref_i = (np.clip(reference, -1.0, 1.0) * 32767).astype(np.int16)
                near_i = near_flat if near_flat.dtype == np.int16 else near_flat.astype(np.int16)
                out = proc.process(near_i, ref_i)
                # RI-002 Exp7：记录本帧 speech_probability(若库暴露)。观测用，不改 DSP。
                try:
                    self._last_speech_probability = float(getattr(proc, "speech_probability", 0.5))
                except Exception:
                    self._last_speech_probability = None
            else:
                near_i = near_flat if near_flat.dtype == np.int16 else near_flat.astype(np.int16)
                out = proc.process(near_i)  # AEC off：far 省略合法
            # 返回值必须满足契约 int16[480]（库返回同 dtype as near，已确保）。
            return out.astype(np.int16, copy=False)
        except Exception as e:
            # 处理异常不 propagate：降级 Identity，保持 Streaming 不挂。
            logger.warning("WebRTCBackend: process 失败，降级 Identity: %s", e)
            self._degraded = True
            return near_flat

    @property
    def last_speech_probability(self):
        """RI-002 Exp7：最近一帧的 DTD/near-activity 代理(speech_probability)。
        只读观测，B2.3 红线遵守：不泄漏 AudioProcessor 对象，只暴露 float。"""
        return self._last_speech_probability

    # -- 生命周期：destroy 显式释放（Streaming 永不销毁 Backend）----------
    def destroy(self) -> None:
        """释放原生资源。Streaming 平台不会调用它；由拥有方在合适时机显式调用。"""
        self._proc_aec = None
        self._proc_noaec = None
        self._degraded = False
