"""ConversationController — playback-completion driven state machine.

TTS_DONE means synthesis is complete and does not restore listening.
PLAYBACK_DONE means final EOS was consumed and the speaker cache drained; only
that event closes the normal speaking turn.
"""
from __future__ import annotations

from enum import Enum
import threading
import uuid

from utils.logger import get_logger
from utils.payloads import RuntimeEvent


logger = get_logger("controller")


class RuntimeState(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    SPEAKING = "speaking"
    INTERRUPTING = "interrupting"
    SHUTDOWN = "shutdown"


class ConversationController:
    """The only owner of conversation runtime state."""

    def __init__(self, dispatcher=None) -> None:
        self._state = RuntimeState.IDLE
        self._lock = threading.RLock()
        self._conversation_id = ""
        self._dispatcher = dispatcher
        self._listeners: dict[RuntimeEvent, list] = {}

    def set_dispatcher(self, dispatcher) -> None:
        self._dispatcher = dispatcher

    # ── Queries ───────────────────────────────────────────────

    @property
    def state(self) -> RuntimeState:
        with self._lock:
            return self._state

    @property
    def is_listening(self) -> bool:
        with self._lock:
            return self._state == RuntimeState.LISTENING

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._state == RuntimeState.SPEAKING

    @property
    def is_idle(self) -> bool:
        with self._lock:
            return self._state == RuntimeState.IDLE

    @property
    def conversation_id(self) -> str:
        with self._lock:
            return self._conversation_id

    @property
    def shutting_down(self) -> bool:
        with self._lock:
            return self._state == RuntimeState.SHUTDOWN

    # ── Optional observers ────────────────────────────────────

    def on(self, event: RuntimeEvent, callback) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def _emit(self, event: RuntimeEvent, **kwargs) -> None:
        for callback in self._listeners.get(event, []):
            try:
                callback(event=event, **kwargs)
            except Exception:
                pass

    # ── Helpers ───────────────────────────────────────────────

    def _set_state_locked(self, new_state: RuntimeState) -> RuntimeState:
        old = self._state
        self._state = new_state
        return old

    def _log_transition(
        self,
        old: RuntimeState,
        new: RuntimeState,
        *,
        reason: str,
    ) -> None:
        logger.info(
            "STATE|"
            f"old={old.value}|new={new.value}|"
            f"conv={self.conversation_id}|reason={reason}"
        )

    def _broadcast(self, event: RuntimeEvent, payload=None) -> None:
        if self._dispatcher is not None:
            self._dispatcher.broadcast(event, payload or {})
        self._emit(event, payload=payload or {})

    # ── ControlListener ───────────────────────────────────────

    def on_control_event(self, event, payload=None) -> None:
        if event == RuntimeEvent.TTS_STARTED:
            self.on_tts_started(payload)
        elif event == RuntimeEvent.TTS_DONE:
            self.on_tts_done(payload)
        elif event == RuntimeEvent.TTS_FAILED:
            self.on_tts_failed(payload)
        elif event == RuntimeEvent.PLAYBACK_DONE:
            self.on_playback_done(payload)

    # ── Public state-machine API ──────────────────────────────

    def start_conversation(self, conversation_id: str = "") -> None:
        with self._lock:
            if self._state == RuntimeState.SHUTDOWN:
                return
            self._conversation_id = conversation_id or uuid.uuid4().hex[:12]
            old = self._set_state_locked(RuntimeState.LISTENING)
        self._log_transition(old, RuntimeState.LISTENING, reason="start")
        self._broadcast(
            RuntimeEvent.START_LISTEN,
            {"conversation_id": self.conversation_id},
        )

    def on_vad_trigger(self) -> None:
        """SPEAKING -> transient INTERRUPTING -> LISTENING.

        The dispatcher is synchronous in this runtime. INTERRUPTING is therefore
        observable in transition logs but the method returns in LISTENING.
        RESET_VAD is deliberately not sent: the user's already captured barge-in
        prefix must remain in speech_frames.
        """
        with self._lock:
            if self._state != RuntimeState.SPEAKING:
                return
            old = self._set_state_locked(RuntimeState.INTERRUPTING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.INTERRUPTING,
            reason="barge_in",
        )
        self._broadcast(
            RuntimeEvent.INTERRUPT,
            {
                "conversation_id": conv_id,
                "reason": "barge_in",
            },
        )
        self.on_interrupt_done()

    def on_interrupt_done(self) -> None:
        with self._lock:
            if self._state != RuntimeState.INTERRUPTING:
                return
            old = self._set_state_locked(RuntimeState.LISTENING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.LISTENING,
            reason="interrupt_done",
        )
        self._broadcast(
            RuntimeEvent.START_LISTEN,
            {
                "conversation_id": conv_id,
                "reason": "barge_in",
            },
        )

    def on_vad_timeout(self) -> None:
        with self._lock:
            if self._state != RuntimeState.LISTENING:
                return
            old = self._set_state_locked(RuntimeState.PROCESSING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.PROCESSING,
            reason="vad_timeout",
        )
        self._broadcast(
            RuntimeEvent.STOP_LISTEN,
            {"conversation_id": conv_id},
        )

    def begin_proactive_output(self, conversation_id: str) -> bool:
        """为提醒等主动播报原子取得语音通道。

        仅 LISTENING 可进入 PROCESSING；若用户输入或其它回复已占用通道则返回
        False，由调用方保留提醒稍后重试。这样 TTS_STARTED 一定在合法状态到达，
        VAD 也会在首帧 PCM 时正常静音。
        """
        with self._lock:
            if self._state != RuntimeState.LISTENING:
                return False
            self._conversation_id = conversation_id
            old = self._set_state_locked(RuntimeState.PROCESSING)

        self._log_transition(old, RuntimeState.PROCESSING, reason="proactive_output")
        self._broadcast(
            RuntimeEvent.STOP_LISTEN,
            {"conversation_id": conversation_id, "reason": "proactive_output"},
        )
        return True

    def on_asr_done(self) -> None:
        pass

    def on_tts_started(self, payload=None) -> None:
        with self._lock:
            if self._state != RuntimeState.PROCESSING:
                logger.debug(
                    "ignoring stale TTS_STARTED in state=%s",
                    self._state.value,
                )
                return
            old = self._set_state_locked(RuntimeState.SPEAKING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.SPEAKING,
            reason="first_pcm",
        )
        self._broadcast(
            RuntimeEvent.MUTE_VAD,
            {"conversation_id": conv_id},
        )

    def on_first_sentence(self) -> None:
        """Deprecated compatibility alias.

        New runtime code should enter SPEAKING only on TTS_STARTED/first PCM.
        """
        self.on_tts_started({"reason": "legacy_first_sentence"})

    def on_tts_done(self, payload=None) -> None:
        """Synthesis finished; keep SPEAKING until PLAYBACK_DONE."""
        with self._lock:
            state = self._state
        logger.info(
            "TTS_DONE_OBSERVED|"
            f"state={state.value}|"
            f"conv={(payload or {}).get('conversation_id', self.conversation_id)}|"
            "waiting_for_playback_done=True"
        )

    def on_tts_eos(self) -> None:
        """Compatibility alias: no state transition on synthesis completion."""
        self.on_tts_done({"conversation_id": self.conversation_id})

    def on_playback_done(self, payload=None) -> None:
        with self._lock:
            if self._state != RuntimeState.SPEAKING:
                logger.info(
                    "PLAYBACK_DONE_IGNORED|"
                    f"state={self._state.value}|"
                    f"conv={(payload or {}).get('conversation_id', '?')}"
                )
                return
            # PLAYBACK_DONE means this turn is fully closed and capture is
            # immediately re-armed below.  The resulting state must therefore
            # be LISTENING, not IDLE; otherwise the next ASR turn cannot enter
            # PROCESSING because on_vad_timeout() only accepts LISTENING.
            old = self._set_state_locked(RuntimeState.LISTENING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.LISTENING,
            reason="playback_done",
        )
        common = {"conversation_id": conv_id, "reason": "playback_done"}
        self._broadcast(RuntimeEvent.ECHO_CLEAN, common)
        self._broadcast(RuntimeEvent.RESET_VAD, common)
        self._broadcast(RuntimeEvent.UNMUTE_VAD, common)
        self._broadcast(RuntimeEvent.START_LISTEN, common)

    def on_tts_failed(self, payload=None) -> None:
        with self._lock:
            if self._state not in (
                RuntimeState.PROCESSING,
                RuntimeState.SPEAKING,
            ):
                return
            old = self._set_state_locked(RuntimeState.LISTENING)
            conv_id = self._conversation_id

        self._log_transition(
            old,
            RuntimeState.LISTENING,
            reason="tts_failed",
        )
        common = {
            "conversation_id": conv_id,
            "reason": (payload or {}).get("reason", "tts_failed"),
        }
        self._broadcast(RuntimeEvent.ECHO_CLEAN, common)
        self._broadcast(RuntimeEvent.RESET_VAD, common)
        self._broadcast(RuntimeEvent.UNMUTE_VAD, common)
        self._broadcast(RuntimeEvent.START_LISTEN, common)

    def shutdown(self) -> None:
        with self._lock:
            if self._state == RuntimeState.SHUTDOWN:
                return
            old = self._set_state_locked(RuntimeState.SHUTDOWN)
            conv_id = self._conversation_id
        self._log_transition(
            old,
            RuntimeState.SHUTDOWN,
            reason="shutdown",
        )
        self._broadcast(
            RuntimeEvent.SHUTDOWN,
            {"conversation_id": conv_id},
        )
