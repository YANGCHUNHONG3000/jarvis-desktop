"""Near-end speech confirmation for barge-in candidates."""
from __future__ import annotations

import numpy as np
import torch


class SileroSpeechGate:
    """Stateful 16 kHz Silero VAD adapter for arbitrary PCM frame sizes."""

    WINDOW_SAMPLES = 512

    def __init__(self, threshold: float = 0.55) -> None:
        self.threshold = float(threshold)
        self._buffer = np.empty(0, dtype=np.float32)
        self._probability = 0.0
        self._available = False
        self._error = ""
        try:
            from silero_vad import load_silero_vad
            self._model = load_silero_vad(onnx=True)
            self._available = True
        except Exception as exc:
            self._model = None
            self._error = str(exc)

    @property
    def available(self) -> bool:
        return self._available

    @property
    def error(self) -> str:
        return self._error

    @property
    def probability(self) -> float:
        return self._probability

    def process(self, pcm: np.ndarray) -> tuple[bool, float]:
        if not self._available:
            return False, 0.0
        samples = np.asarray(pcm, dtype=np.int16).reshape(-1).astype(np.float32) / 32768.0
        self._buffer = np.concatenate((self._buffer, samples))
        while self._buffer.size >= self.WINDOW_SAMPLES:
            window = self._buffer[:self.WINDOW_SAMPLES]
            self._buffer = self._buffer[self.WINDOW_SAMPLES:]
            tensor = torch.from_numpy(window.copy())
            self._probability = float(self._model(tensor, 16000).item())
        return self._probability >= self.threshold, self._probability

    def reset(self) -> None:
        self._buffer = np.empty(0, dtype=np.float32)
        self._probability = 0.0
        if self._model is not None and hasattr(self._model, "reset_states"):
            self._model.reset_states()
