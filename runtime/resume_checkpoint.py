"""Pluggable persistence boundary for interrupted task checkpoints.

The runtime uses an in-memory implementation today.  A future conversation or
task-memory backend can implement ``ResumeCheckpointStore`` without changing
TTS, Player, or barge-in routing.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import threading
import time
import uuid
from typing import Protocol


@dataclass(frozen=True)
class ResumeCheckpoint:
    segments: tuple[str, ...]
    source_conversation_id: str
    created_at: float = field(default_factory=time.time)
    state: str = "paused"
    replacement_task_id: str = ""
    checkpoint_id: str = field(default_factory=lambda: uuid.uuid4().hex)


class ResumeCheckpointStore(Protocol):
    def save(self, checkpoint: ResumeCheckpoint) -> None: ...
    def peek(self) -> ResumeCheckpoint | None: ...
    def peek_previous(self) -> ResumeCheckpoint | None: ...
    def consume(self) -> ResumeCheckpoint | None: ...
    def consume_previous(self) -> ResumeCheckpoint | None: ...
    def supersede(self, replacement_task_id: str) -> None: ...
    def cancel(self) -> None: ...


class InMemoryResumeCheckpointStore:
    """Session-scoped default; keeps terminal checkpoints as transition history."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: ResumeCheckpoint | None = None
        self._suspended: list[ResumeCheckpoint] = []
        self._history: list[ResumeCheckpoint] = []

    def save(self, checkpoint: ResumeCheckpoint) -> None:
        with self._lock:
            if self._current is not None:
                self._history.append(replace(self._current, state="superseded"))
                self._suspended.append(self._current)
            self._current = checkpoint

    def peek(self) -> ResumeCheckpoint | None:
        with self._lock:
            return self._current

    def peek_previous(self) -> ResumeCheckpoint | None:
        with self._lock:
            return self._suspended[-1] if self._suspended else None

    def consume(self) -> ResumeCheckpoint | None:
        with self._lock:
            checkpoint = self._current
            if checkpoint is not None:
                self._history.append(replace(checkpoint, state="resumed"))
                self._current = None
            return checkpoint

    def consume_previous(self) -> ResumeCheckpoint | None:
        """Resume the prior task while preserving the currently paused one."""
        with self._lock:
            if not self._suspended:
                return None
            checkpoint = self._suspended.pop()
            if self._current is not None:
                self._suspended.append(self._current)
            self._history.append(replace(checkpoint, state="resumed"))
            self._current = None
            return checkpoint

    def supersede(self, replacement_task_id: str) -> None:
        with self._lock:
            if self._current is not None:
                self._history.append(replace(
                    self._current,
                    state="superseded",
                    replacement_task_id=replacement_task_id,
                ))
                self._suspended.append(replace(
                    self._current,
                    replacement_task_id=replacement_task_id,
                ))
                self._current = None

    def cancel(self) -> None:
        with self._lock:
            if self._current is not None:
                self._history.append(replace(self._current, state="cancelled"))
                self._current = None

    @property
    def history(self) -> tuple[ResumeCheckpoint, ...]:
        with self._lock:
            return tuple(self._history)
