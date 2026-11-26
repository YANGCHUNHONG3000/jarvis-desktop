"""
providers.py — ASR Provider 抽象（Commit 2：火山云 ASR 上线）

ASRProvider Protocol: transcribe(pcm: bytes, segment_id: str) -> str
  - SenseVoiceProvider : 本地离线引擎（诊断/离线 fallback，慢 ~95s/段）
  - VolcASRProvider    : 火山流式语音识别大模型（默认生产，快，秒级）

切换: 环境变量 JARVIS_ASR_PROVIDER = "volc"（默认）| "sensevoice"
红线: volc 失败 → 抛异常让 worker 记日志跳过该段，绝不静默回退本地 95s ASR。
"""
import io
import os
import sys

import numpy as np

from config import SAMPLE_RATE


class ASRProvider:
    """基类/接口。子类必须实现 transcribe。"""

    name = "base"

    def load(self):  # noqa: B027
        """可选：预加载模型/连接（SenseVoice 需要）"""

    def transcribe(self, pcm: bytes, segment_id: str = "") -> str:
        raise NotImplementedError


class SenseVoiceProvider(ASRProvider):
    """本地 SenseVoiceSmall（CPU），输入裸 PCM16 mono。"""

    name = "sensevoice"

    def __init__(self):
        self._engine = None

    def load(self):
        if self._engine is None:
            from asr.sensevoice import SenseVoiceEngine
            self._engine = SenseVoiceEngine()
            self._engine.load()

    def transcribe(self, pcm: bytes, segment_id: str = "") -> str:
        if self._engine is None:
            self.load()
        # 裸 PCM16 → WAV 缓冲（SenseVoice 需 WAV）
        import soundfile as sf
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        buf = io.BytesIO()
        sf.write(buf, arr, SAMPLE_RATE, format="WAV")
        return self._engine.transcribe(buf.getvalue())


class VolcASRProvider(ASRProvider):
    """火山流式语音识别大模型（sauc/bigmodel WSS）。输入裸 PCM16 mono。"""

    name = "volc"

    def __init__(self, log_fn=None):
        self._log_fn = log_fn or (lambda *a, **k: None)
        self._transcribe = None

    def load(self):
        # 延迟 import，避免 probes 在非 ASR 路径报错
        from asr.volc_core import transcribe_pcm, _legacy_key
        _legacy_key()
        self._transcribe = transcribe_pcm

    def transcribe(self, pcm: bytes, segment_id: str = "") -> str:
        if self._transcribe is None:
            self.load()

        import asyncio
        try:
            text = asyncio.run(self._transcribe(pcm))
        except Exception as e:
            self._log_fn(f"volc asr error: {type(e).__name__}: {e}")
            raise
        return (text or "").strip()


def get_provider() -> ASRProvider:
    """按环境变量返回 Provider 实例。默认火山云 ASR。"""
    kind = os.environ.get("JARVIS_ASR_PROVIDER", "volc").strip().lower()
    if kind == "sensevoice":
        return SenseVoiceProvider()
    # 默认/其他：火山云
    return VolcASRProvider()
