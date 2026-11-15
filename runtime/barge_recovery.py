"""Confirmation guard for noise-triggered barge-in candidates."""
from __future__ import annotations

import time


class BargeRecoveryGuard:
    """Auto-resume a checkpoint when interruption produced no user text."""

    def __init__(self, timeout_seconds: float = 4.0) -> None:
        self.timeout_seconds = timeout_seconds
        self._checkpoint_id = ""
        self._deadline = 0.0
        self._armed = False

    def observe(self, checkpoint_id: str, now: float | None = None) -> None:
        if not checkpoint_id or checkpoint_id == self._checkpoint_id:
            return
        self._checkpoint_id = checkpoint_id
        self._deadline = (time.monotonic() if now is None else now) + self.timeout_seconds
        self._armed = True

    def confirm_user_text(self) -> None:
        self._armed = False

    def should_resume(self, *, checkpoint_id: str, listening: bool,
                      voice_active: bool, asr_busy: bool, audio_pending: bool,
                      text_pending: bool, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        if not self._armed or checkpoint_id != self._checkpoint_id:
            return False
        if current < self._deadline:
            return False
        if not listening or voice_active or asr_busy or audio_pending or text_pending:
            return False
        self._armed = False
        return True
