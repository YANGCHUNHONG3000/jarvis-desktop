"""
sensevoice.py — SenseVoice 模型封装（全局只加载一次）
"""
import io
import re
import numpy as np
from funasr import AutoModel
from config import ASR_MODEL_DIR, ASR_MODEL_NAME, SAMPLE_RATE

class SenseVoiceEngine:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._model = None
        return cls._instance

    def load(self, device="cpu"):
        if self._model is None:
            self._model = AutoModel(
                model=ASR_MODEL_NAME,
                model_dir=ASR_MODEL_DIR,
                device=device,
                disable_update=True,
            )

    def transcribe(self, wav_bytes: bytes) -> str:
        """输入 WAV 字节，返回识别文本"""
        import wave as _w
        with _w.open(io.BytesIO(wav_bytes), "rb") as wf:
            arr = np.frombuffer(
                wf.readframes(wf.getnframes()), dtype=np.int16
            ).astype(np.float32) / 32768.0

        r = self._model.generate(input=arr, language="zh", use_itn=False)
        result_obj = r[0]
        if isinstance(result_obj, dict):
            raw = result_obj.get("text", "")
        else:
            raw = str(result_obj).strip()
        raw = re.sub(r"<\|[^|]*\|>", "", raw).strip()
        return raw
