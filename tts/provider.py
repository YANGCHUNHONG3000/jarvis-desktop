"""TTS provider contracts.

The legacy one-shot ``synthesize_stream`` method remains for compatibility.
Production low-latency providers should also implement ``start_stream`` so one
logical assistant reply can keep one server-side TTS session open while text is
fed incrementally and audio is received concurrently.
"""
from __future__ import annotations

from typing import Iterator, Protocol, runtime_checkable

from utils.payloads import PCMChunk, Sentence


@runtime_checkable
class TTSStreamSession(Protocol):
    """Thread-safe handle for one duplex TTS session."""

    @property
    def session_id(self) -> str:
        ...

    @property
    def input_finished(self) -> bool:
        ...

    @property
    def finished(self) -> bool:
        ...

    def send_text(self, text: str) -> None:
        """Append text to the current server-side session."""
        ...

    def finish_input(self) -> None:
        """Declare that no more text belongs to this reply."""
        ...

    def get_audio(self, timeout: float = 0.0) -> bytes | None:
        """Return one non-empty PCM block, or None when none is ready."""
        ...

    def cancel(self) -> None:
        """Cancel this session. Must be safe from a non-async thread."""
        ...


@runtime_checkable
class TTSProvider(Protocol):
    """Provider surface consumed by ``TTSWorker``."""

    def start_stream(
        self,
        *,
        conversation_id: str,
        sentence_id: int,
    ) -> TTSStreamSession:
        """Start one duplex stream for one logical assistant reply."""
        ...

    def synthesize_stream(self, sentence: Sentence) -> Iterator[PCMChunk]:
        """Legacy one-shot compatibility API."""
        ...

    def close(self) -> None:
        ...
