"""TTS Worker — one logical reply, one or more bounded TTS Sessions.

Sentences from one reply are collected through ``is_last`` and partitioned on
natural boundaries.  Each bounded fragment gets its own provider Session while
all PCM is forwarded into one logical playback batch.

Lifecycle invariants for a normal reply:
- one or more provider.start_stream() calls
- one TTS_STARTED (first non-empty PCM)
- one finish_input() per provider Session
- one terminal PCMChunk(is_last=True)
- one TTS_DONE

INTERRUPT increments output_epoch and cancels the active Session. No terminal
PCM, TTS_DONE, or TTS_FAILED is emitted for an interrupted reply.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import queue as q
import threading
import time
from typing import Iterator

from tts.provider import TTSProvider, TTSStreamSession
import tts.volc  # trigger provider registration
from tts.registry import TTSProviderRegistry
from tts.selection import select_tts_provider
from runtime.resume_checkpoint import (
    InMemoryResumeCheckpointStore,
    ResumeCheckpoint,
    ResumeCheckpointStore,
)
from utils.logger import get_logger
from utils.payloads import (
    CancellationToken,
    PCMChunk,
    RuntimeEvent,
    Sentence,
    TTSProviderError,
    TTSTimeoutError,
)
from utils.queues import PCMQueue, SentenceQueue


logger = get_logger("tts")

HEARTBEAT_INTERVAL_SECONDS = 1.0
QUEUE_STALL_THRESHOLD_SECONDS = 2.0
REPLY_SENTENCE_GAP_TIMEOUT_SECONDS = 5.0
FIRST_AUDIO_TIMEOUT_SECONDS = 15.0
# SessionFinished 不应从 finish_input() 开始使用单一固定倒计时。
#
# SESSION_FINISH_IDLE_TIMEOUT_SECONDS:
#   已经收到过音频后，连续这么久没有新音频且仍未 SessionFinished，
#   才认为服务端尾部卡死。
#
# SESSION_FINISH_HARD_TIMEOUT_SECONDS:
#   防止服务端通过极慢、零星的数据无限延长 Session。
SESSION_FINISH_IDLE_TIMEOUT_SECONDS = 20.0
SESSION_FINISH_HARD_TIMEOUT_SECONDS = 120.0

# 兼容可能引用旧常量名的测试或外部代码。
# 新语义是“最后音频后的空闲超时”，不再是 finish_input 后总时限。
SESSION_FINISH_TIMEOUT_SECONDS = SESSION_FINISH_IDLE_TIMEOUT_SECONDS
AUDIO_POLL_SECONDS = 0.01
TEXT_BUFFER_MAX_DELAY_SECONDS = 0.12
TEXT_FRAGMENT_TARGET_CHARS = 28
# Controlled Volc experiments completed every natural segment up to 93 chars,
# while one 639-char Session stalled. Keep a conservative hard ceiling.
TEXT_FRAGMENT_MAX_CHARS = 28
TEXT_FRAGMENT_MIN_SPLIT_CHARS = 12
PARALLEL_PREFETCH_WINDOW = 3
# Long replies wait for the first segment to complete before playback.  Keep
# that first segment deliberately shorter than the steady-state segments so
# smooth playback does not cost an ~8 second startup pause.
FIRST_SEGMENT_MAX_CHARS = 28
# Production evidence on 2026-08-11 showed the Volc stream repeatedly running
# slower than playback (including 10-40 second holes after the first PCM).  A
# small byte threshold cannot protect continuity when generation RTF is > 1.
# Single-segment replies are therefore completed before playback opens.  Long
# replies complete the initial prefetch window before opening, then retain the
# rolling prefetch pipeline for the remaining segments.


@dataclass
class ReplyStreamContext:
    stream_id: str
    conversation_id: str
    first_sentence_id: int
    epoch: int
    interruptible: bool
    source_ids: list[int] = field(default_factory=list)
    total_chars: int = 0


class _LegacyStreamSession(TTSStreamSession):
    """Compatibility adapter for tests/providers exposing only synthesize_stream.

    It buffers text until finish_input(), then calls the legacy provider exactly
    once in a helper thread. Production Volc uses the true duplex API.
    """

    def __init__(
        self,
        provider,
        *,
        conversation_id: str,
        sentence_id: int,
    ) -> None:
        self._provider = provider
        self._conversation_id = conversation_id
        self._sentence_id = sentence_id
        self._session_id = f"legacy-{time.monotonic_ns()}"
        self._parts: list[str] = []
        self._audio: q.Queue[bytes | BaseException | object] = q.Queue()
        self._input_finished = threading.Event()
        self._finished = threading.Event()
        self._cancelled = threading.Event()
        self._end = object()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def input_finished(self) -> bool:
        return self._input_finished.is_set()

    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    def send_text(self, text: str) -> None:
        clean = (text or "").strip()
        if clean:
            self._parts.append(clean)

    def finish_input(self) -> None:
        if self._input_finished.is_set():
            return
        self._input_finished.set()
        threading.Thread(
            target=self._run,
            name="LegacyTTSAdapter",
            daemon=True,
        ).start()

    def get_audio(self, timeout: float = 0.0) -> bytes | None:
        try:
            item = self._audio.get(timeout=max(0.0, timeout))
        except q.Empty:
            return None
        if item is self._end:
            return None
        if isinstance(item, BaseException):
            raise item
        return item

    def cancel(self) -> None:
        self._cancelled.set()

    def _run(self) -> None:
        try:
            merged = _merge_text_parts(self._parts)
            sentence = Sentence(
                text=merged,
                conversation_id=self._conversation_id,
                sentence_id=self._sentence_id,
                is_last=True,
                interruptible=True,
            )
            for chunk in self._provider.synthesize_stream(sentence):
                if self._cancelled.is_set():
                    break
                if chunk.data:
                    self._audio.put(chunk.data)
        except BaseException as exc:
            self._audio.put(exc)
        finally:
            self._finished.set()
            self._audio.put(self._end)


class _TextFragmentBuffer:
    def __init__(self) -> None:
        self._parts: list[str] = []
        self._chars = 0
        self._first_added_ts = 0.0

    @property
    def empty(self) -> bool:
        return not self._parts

    @property
    def age(self) -> float:
        if self.empty:
            return 0.0
        return time.monotonic() - self._first_added_ts

    def add(self, text: str) -> list[str]:
        """Add natural pieces and return fragments ready to send now."""
        ready: list[str] = []
        for piece in _split_natural_text(text):
            if not piece:
                continue
            if self._parts and self._chars + len(piece) > TEXT_FRAGMENT_MAX_CHARS:
                ready.append(self.flush())
            if not self._parts:
                self._first_added_ts = time.monotonic()
            self._parts.append(piece)
            self._chars += len(piece)
            if self._chars >= TEXT_FRAGMENT_TARGET_CHARS:
                ready.append(self.flush())
        return [item for item in ready if item]

    def flush(self) -> str:
        text = _merge_text_parts(self._parts)
        self._parts = []
        self._chars = 0
        self._first_added_ts = 0.0
        return text


def _merge_text_parts(parts: list[str]) -> str:
    if not parts:
        return ""
    merged = parts[0]
    for part in parts[1:]:
        needs_space = (
            bool(merged)
            and bool(part)
            and merged[-1].isascii()
            and merged[-1].isalnum()
            and part[0].isascii()
            and part[0].isalnum()
        )
        merged += (" " if needs_space else "") + part
    return merged


def _split_natural_text(text: str) -> list[str]:
    """Split only oversized text at natural punctuation/newlines.

    Normal SentenceBuilder output is already semantic. A short sentence remains
    intact. Text without a suitable boundary is sent whole rather than hard-cut.
    """
    clean = (text or "").strip()
    if not clean or len(clean) <= TEXT_FRAGMENT_MAX_CHARS:
        return [clean] if clean else []

    marks = (
        "\n\n", "\n", "。", "！", "？", "；", "，", "、", "：",
        ". ", "! ", "? ", "; ", ", ", ": ",
    )
    result: list[str] = []
    remaining = clean

    while len(remaining) > TEXT_FRAGMENT_MAX_CHARS:
        window = remaining[:TEXT_FRAGMENT_MAX_CHARS]
        cut = -1
        for mark in marks:
            pos = window.rfind(mark)
            if pos >= TEXT_FRAGMENT_MIN_SPLIT_CHARS:
                cut = max(cut, pos + len(mark))
        if cut < TEXT_FRAGMENT_MIN_SPLIT_CHARS:
            # A provider Session must remain bounded even when the model emits
            # an unpunctuated run. Hard-cut only as the final fallback.
            cut = TEXT_FRAGMENT_MAX_CHARS
        piece = remaining[:cut].strip()
        if piece:
            result.append(piece)
        remaining = remaining[cut:].strip()

    if remaining:
        result.append(remaining)
    return result


class TTSWorker:
    """Bridge one logical reply into bounded sequential TTS Sessions."""

    def __init__(
        self,
        provider: TTSProvider | None = None,
        cancel_token: CancellationToken | None = None,
        controller=None,
        dispatcher=None,
        resume_store: ResumeCheckpointStore | None = None,
    ) -> None:
        if provider is not None:
            self._provider = provider
        else:
            provider_name = select_tts_provider()
            try:
                self._provider = TTSProviderRegistry.create(provider_name)
            except Exception:
                if provider_name != "volc":
                    raise
                # Registry APIs differ across older project revisions. The
                # explicit fallback keeps the production provider available.
                from tts.volc import VolcTTSProvider

                self._provider = VolcTTSProvider()
        self._cancel = cancel_token or CancellationToken()
        self._controller = controller
        self._dispatcher = dispatcher
        self._resume_store = resume_store or InMemoryResumeCheckpointStore()

        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()

        self._total_sentences = 0
        self._completed_streams = 0
        self._total_streams = 0

        # Interrupt and PCM put share one lock. This closes the race:
        # interrupt check -> Player flush -> old PCM put.
        self._output_lock = threading.Lock()
        self._output_epoch = 0
        self._pending_interrupt = False
        self._active_epoch: int | None = None
        self._active_interruptible = True
        self._active_session: TTSStreamSession | None = None
        self._active_sessions: set[TTSStreamSession] = set()

        self._meta_lock = threading.Lock()
        self._phase = "created"
        self._phase_since = time.monotonic()
        self._current_stream_id = ""
        self._current_conversation_id = ""
        self._current_sentence_ids: tuple[int, ...] = ()
        self._last_dequeue_ts = 0.0
        self._last_stall_log_ts = 0.0

        self._prefetched_sentence: Sentence | None = None
        # Resumable speech snapshot.  Segment PCM byte counts are compared with
        # Player's actually rendered byte count on INTERRUPT, so "continue"
        # resumes from a conservative natural boundary instead of asking the
        # LLM to guess what the user heard.
        self._active_segments: list[str] = []
        self._active_segment_pcm_bytes: list[int] = []

    # ── ControlListener ───────────────────────────────────────

    def on_control_event(self, event, payload=None) -> None:
        if event == RuntimeEvent.INTERRUPT:
            payload = payload or {}
            conv_id = payload.get("conversation_id", "?")
            reason = payload.get("reason", "interrupt")

            sessions_to_cancel: list[TTSStreamSession] = []
            checkpoint_to_save: ResumeCheckpoint | None = None
            with self._output_lock:
                old_epoch = self._output_epoch
                self._output_epoch += 1
                active = self._active_epoch is not None
                interruptible = self._active_interruptible
                self._pending_interrupt = active and interruptible
                if self._pending_interrupt:
                    sessions_to_cancel = list(self._active_sessions)
                    if self._active_session is not None:
                        sessions_to_cancel.append(self._active_session)
                    played_bytes = int(payload.get("played_pcm_bytes", 0) or 0)
                    boundary = 0
                    cumulative = 0
                    for index, pcm_bytes in enumerate(
                        self._active_segment_pcm_bytes
                    ):
                        cumulative += pcm_bytes
                        if pcm_bytes > 0 and cumulative <= played_bytes:
                            boundary = index + 1
                        else:
                            break
                    # Repeat a partially played segment; never skip unheard
                    # text.  Fully rendered segments are omitted.
                    remaining_segments = tuple(
                        self._active_segments[boundary:]
                    )
                    checkpoint_to_save = ResumeCheckpoint(
                        segments=remaining_segments,
                        source_conversation_id=conv_id,
                    )

            logger.info(
                "TTS_INTERRUPT|"
                f"conv={conv_id}|reason={reason}|"
                f"old_epoch={old_epoch}|new_epoch={old_epoch + 1}|"
                f"active={active}|interruptible={interruptible}"
            )
            if active and interruptible:
                logger.info(
                    "TTS_RESUME_SNAPSHOT|"
                    f"conv={conv_id}|played_pcm_bytes="
                    f"{int(payload.get('played_pcm_bytes', 0) or 0)}|"
                    f"remaining_segments={len(remaining_segments)}"
                )

            for session in dict.fromkeys(sessions_to_cancel):
                session.cancel()
            # Persistence is deliberately outside the PCM/epoch lock. A future
            # SQLite or memory-service adapter must never stall audio teardown.
            if checkpoint_to_save is not None:
                self._resume_store.save(checkpoint_to_save)
            if active and not interruptible:
                logger.info(
                    "TTS_INTERRUPT_DEFERRED|"
                    f"conv={conv_id}|active_epoch={self._active_epoch}"
                )

        elif event == RuntimeEvent.SHUTDOWN:
            self._cancel.cancel()
            self._heartbeat_stop.set()
            with self._output_lock:
                sessions = list(self._active_sessions)
                if self._active_session is not None:
                    sessions.append(self._active_session)
            for session in dict.fromkeys(sessions):
                session.cancel()
            logger.info("tts: SHUTDOWN via Dispatcher")

    # ── Lifecycle ─────────────────────────────────────────────

    def take_resume_sentences(self, conversation_id: str) -> list[Sentence]:
        """Consume the interrupted remainder as a new logical TTS reply."""
        return self._checkpoint_sentences(
            self._resume_store.consume(), conversation_id)

    def take_previous_resume_sentences(
        self, conversation_id: str
    ) -> list[Sentence]:
        """Consume the prior suspended task at its exact playback boundary."""
        return self._checkpoint_sentences(
            self._resume_store.consume_previous(), conversation_id)

    @staticmethod
    def _checkpoint_sentences(
        checkpoint: ResumeCheckpoint | None,
        conversation_id: str,
    ) -> list[Sentence]:
        segments = list(checkpoint.segments) if checkpoint is not None else []
        return [
            Sentence(
                text=text,
                conversation_id=conversation_id,
                sentence_id=index,
                is_last=index == len(segments) - 1,
                interruptible=True,
            )
            for index, text in enumerate(segments)
        ]

    def supersede_resume(self, replacement_task_id: str) -> None:
        self._resume_store.supersede(replacement_task_id)

    def cancel_resume(self) -> None:
        self._resume_store.cancel()

    @property
    def has_resume(self) -> bool:
        checkpoint = self._resume_store.peek()
        return bool(checkpoint and checkpoint.segments)

    @property
    def has_previous_resume(self) -> bool:
        checkpoint = self._resume_store.peek_previous()
        return bool(checkpoint and checkpoint.segments)

    @property
    def resume_checkpoint_id(self) -> str:
        checkpoint = self._resume_store.peek()
        return checkpoint.checkpoint_id if checkpoint is not None else ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def total_sentences(self) -> int:
        return self._total_sentences

    @property
    def total_streams(self) -> int:
        return self._total_streams

    @property
    def total_batches(self) -> int:
        """Compatibility alias for existing metrics/tests."""
        return self._total_streams

    def start(self) -> None:
        if self.running:
            return
        self._heartbeat_stop.clear()
        self._set_phase("waiting")
        self._thread = threading.Thread(
            target=self._worker,
            name="TTSWorker",
            daemon=True,
        )
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop,
            name="TTSHeartbeat",
            daemon=True,
        )
        self._thread.start()
        self._heartbeat_thread.start()
        logger.info("tts worker started")

    def stop(self) -> None:
        self._cancel.cancel()
        self._heartbeat_stop.set()
        with self._output_lock:
            sessions = list(self._active_sessions)
            if self._active_session is not None:
                sessions.append(self._active_session)
        for session in dict.fromkeys(sessions):
            session.cancel()
        if self._thread:
            self._thread.join(timeout=3.0)
        if self._heartbeat_thread:
            self._heartbeat_thread.join(timeout=1.0)
        close = getattr(self._provider, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                logger.warning(f"tts provider close failed: {exc}")
        self._set_phase("stopped")
        logger.info(
            "tts worker stopped "
            f"(sentences={self._total_sentences}, streams={self._total_streams})"
        )

    # ── Worker ────────────────────────────────────────────────

    def _worker(self) -> None:
        while not self._cancel.cancelled:
            try:
                self._work_loop()
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:
                logger.error(
                    f"tts worker crashed: {exc}, restarting...",
                    exc_info=True,
                )
                self._clear_active_stream()
                self._set_phase("recovering")
                time.sleep(0.5)
                self._set_phase("waiting")

    def _work_loop(self) -> None:
        while not self._cancel.cancelled:
            self._set_phase("waiting")
            first = self._get_next_sentence(timeout=0.5)
            if first is None:
                continue
            if self._cancel.cancelled:
                return
            self._total_streams += 1
            self._stream_reply(first)

    def _get_next_sentence(self, *, timeout: float) -> Sentence | None:
        if self._prefetched_sentence is not None:
            sentence = self._prefetched_sentence
            self._prefetched_sentence = None
            return sentence
        try:
            sentence: Sentence = SentenceQueue.get(timeout=timeout)
        except q.Empty:
            return None
        self._record_dequeue(sentence)
        return sentence

    def _get_sentence_nowait(self) -> Sentence | None:
        try:
            sentence: Sentence = SentenceQueue.get_nowait()
        except q.Empty:
            return None
        self._record_dequeue(sentence)
        return sentence

    def _record_dequeue(self, sentence: Sentence) -> None:
        now = time.monotonic()
        with self._meta_lock:
            self._last_dequeue_ts = now
        logger.info(
            "TTS_DEQUEUE|"
            f"conv={sentence.conversation_id}|sent={sentence.sentence_id}|"
            f"last={sentence.is_last}|chars={len(sentence.text)}|"
            f"q={SentenceQueue.qsize()}|ts={now:.6f}"
        )

    def _new_context(self, first: Sentence) -> ReplyStreamContext:
        with self._output_lock:
            epoch = self._output_epoch
            self._active_epoch = epoch
            self._active_interruptible = bool(first.interruptible)
            self._pending_interrupt = False

        raw = (
            f"{first.conversation_id}|{first.sentence_id}|{time.monotonic_ns()}"
        ).encode("utf-8")
        return ReplyStreamContext(
            stream_id=hashlib.sha1(raw).hexdigest()[:12],
            conversation_id=first.conversation_id,
            first_sentence_id=first.sentence_id,
            epoch=epoch,
            interruptible=bool(first.interruptible),
            source_ids=[first.sentence_id],
            total_chars=len(first.text or ""),
        )

    def _start_provider_session(
        self,
        context: ReplyStreamContext,
    ) -> TTSStreamSession:
        start_stream = getattr(self._provider, "start_stream", None)
        if callable(start_stream):
            return start_stream(
                conversation_id=context.conversation_id,
                sentence_id=context.first_sentence_id,
            )
        logger.warning(
            "TTS_LEGACY_PROVIDER_ADAPTER|"
            f"provider={type(self._provider).__name__}"
        )
        return _LegacyStreamSession(
            self._provider,
            conversation_id=context.conversation_id,
            sentence_id=context.first_sentence_id,
        )

    def _stream_reply(self, first: Sentence) -> None:
        context = self._new_context(first)
        self._total_sentences += 1
        self._set_current_context(context)
        self._set_phase("collecting_reply")

        started = False
        interrupted = False
        failed = False
        chunk_index = 0
        total_pcm_bytes = 0
        stream_started_ts = time.monotonic()

        try:
            sentences = self._collect_complete_reply(first, context)
            segments = self._build_bounded_segments(sentences)
            if not segments:
                raise self._make_provider_error(
                    "Reply contained no speakable text", reason="empty_text"
                )
            with self._output_lock:
                self._active_segments = list(segments)
                self._active_segment_pcm_bytes = [0] * len(segments)

            logger.info(
                "TTS_SYNTH_START|"
                f"stream={context.stream_id}|conv={context.conversation_id}|"
                f"source_ids={tuple(context.source_ids)}|"
                f"chars={context.total_chars}|segments={len(segments)}|"
                f"interruptible={context.interruptible}|epoch={context.epoch}"
            )

            if (
                len(segments) > 1
                and bool(getattr(self._provider, "supports_parallel_streams", False))
            ):
                self._stream_parallel_segments(
                    context,
                    segments,
                    stream_started_ts=stream_started_ts,
                )
                return

            for segment_index, segment_text in enumerate(segments, start=1):
                if self._stream_interrupted(context):
                    interrupted = True
                    self._log_interrupt_drop(context)
                    break

                self._set_phase("starting_segment")
                session = self._start_provider_session(context)
                if session is None:
                    raise self._make_provider_error(
                        "Provider start_stream returned no Session",
                        reason="invalid_stream_session",
                    )
                with self._output_lock:
                    self._active_session = session
                    self._active_sessions.add(session)

                segment_started_ts = time.monotonic()
                self._set_phase("streaming")
                self._send_fragment(
                    session, segment_text, context, segment_index
                )
                session.finish_input()
                input_finish_ts = time.monotonic()
                logger.info(
                    "TTS_INPUT_FINISH|"
                    f"stream={context.stream_id}|session={session.session_id}|"
                    f"segment={segment_index}/{len(segments)}|"
                    f"chars={len(segment_text)}|ts={input_finish_ts:.6f}"
                )

                segment_saw_audio = False
                last_audio_ts = 0.0
                startup_buffer: list[bytes] = []
                startup_buffer_bytes = 0
                buffer_complete_segment_before_playback = len(segments) == 1

                def emit_audio(data: bytes) -> None:
                    nonlocal started, chunk_index, total_pcm_bytes
                    if not started:
                        started = True
                        first_pcm_ts = time.monotonic()
                        logger.info(
                            "TTS_FIRST_PCM|"
                            f"stream={context.stream_id}|"
                            f"conv={context.conversation_id}|"
                            f"source_ids={tuple(context.source_ids)}|"
                            f"latency_ms="
                            f"{(first_pcm_ts-stream_started_ts)*1000:.1f}|"
                            f"bytes={len(data)}|"
                            f"startup_buffer_bytes={startup_buffer_bytes}"
                        )
                        if self._dispatcher is not None:
                            self._dispatcher.broadcast(
                                RuntimeEvent.TTS_STARTED,
                                {
                                    "conversation_id": context.conversation_id,
                                    "stream_id": context.stream_id,
                                },
                            )

                    chunk = PCMChunk(
                        data=data,
                        conversation_id=context.conversation_id,
                        sentence_id=context.first_sentence_id,
                        chunk_index=chunk_index,
                        is_last=False,
                    )
                    put_result = self._put_chunk_if_current(context, chunk)
                    if put_result == "interrupt":
                        raise InterruptedError("TTS reply interrupted")
                    if put_result == "full":
                        raise self._make_provider_error(
                            "PCMQueue is full", reason="pcm_queue_full"
                        )
                    chunk_index += 1
                    total_pcm_bytes += len(data)

                while not self._cancel.cancelled:
                    if self._stream_interrupted(context):
                        interrupted = True
                        session.cancel()
                        self._log_interrupt_drop(context)
                        break

                    data = session.get_audio(timeout=AUDIO_POLL_SECONDS)
                    if data:
                        with self._output_lock:
                            self._active_segment_pcm_bytes[
                                segment_index - 1
                            ] += len(data)
                        if not started:
                            startup_buffer.append(data)
                            startup_buffer_bytes += len(data)
                            if not buffer_complete_segment_before_playback:
                                for buffered in startup_buffer:
                                    emit_audio(buffered)
                                startup_buffer.clear()
                        else:
                            emit_audio(data)
                        segment_saw_audio = True
                        last_audio_ts = time.monotonic()

                    if session.finished:
                        # Drain PCM queued immediately before SessionFinished.
                        while True:
                            tail_audio = session.get_audio(timeout=0.0)
                            if not tail_audio:
                                break
                            with self._output_lock:
                                self._active_segment_pcm_bytes[
                                    segment_index - 1
                                ] += len(tail_audio)
                            if not started:
                                startup_buffer.append(tail_audio)
                                startup_buffer_bytes += len(tail_audio)
                            else:
                                emit_audio(tail_audio)
                            segment_saw_audio = True
                            last_audio_ts = time.monotonic()
                        if not started and startup_buffer:
                            for buffered in startup_buffer:
                                emit_audio(buffered)
                            startup_buffer.clear()
                        break

                    now = time.monotonic()
                    if (
                        segment_saw_audio
                        and last_audio_ts > 0.0
                        and now - last_audio_ts
                        > SESSION_FINISH_IDLE_TIMEOUT_SECONDS
                    ):
                        session.cancel()
                        raise TTSTimeoutError(
                            "TTS segment stopped producing audio without "
                            f"SessionFinished (segment {segment_index}/"
                            f"{len(segments)})"
                        )
                    if now - input_finish_ts > SESSION_FINISH_HARD_TIMEOUT_SECONDS:
                        session.cancel()
                        raise TTSTimeoutError(
                            "TTS segment did not finish within hard timeout "
                            f"(segment {segment_index}/{len(segments)})"
                        )
                    if (
                        not segment_saw_audio
                        and now - segment_started_ts > FIRST_AUDIO_TIMEOUT_SECONDS
                    ):
                        session.cancel()
                        raise TTSTimeoutError(
                            "No first PCM within "
                            f"{FIRST_AUDIO_TIMEOUT_SECONDS}s for segment "
                            f"{segment_index}/{len(segments)}"
                        )

                with self._output_lock:
                    if self._active_session is session:
                        self._active_session = None
                    self._active_sessions.discard(session)

                if interrupted or self._cancel.cancelled:
                    break
                if not segment_saw_audio:
                    raise self._make_provider_error(
                        "Provider completed a segment without non-empty PCM",
                        reason="empty_audio",
                    )
                logger.info(
                    "TTS_SEGMENT_DONE|"
                    f"stream={context.stream_id}|session={session.session_id}|"
                    f"segment={segment_index}/{len(segments)}|"
                    f"chars={len(segment_text)}"
                )

            if self._cancel.cancelled:
                return
            if not interrupted and self._stream_interrupted(context):
                interrupted = True
                self._log_interrupt_drop(context)

            if not interrupted:
                terminal_result = self._put_terminal_if_current(
                    context, chunk_index=chunk_index
                )
                if terminal_result == "interrupt":
                    interrupted = True
                    self._log_interrupt_drop(context)
                elif terminal_result == "full":
                    failed = True
                    self._emit_tts_failed(
                        context,
                        reason="terminal_pcm_queue_full",
                        detail="PCMQueue full while writing final EOS",
                        put_terminal=False,
                    )
                else:
                    elapsed_ms = (time.monotonic() - stream_started_ts) * 1000
                    logger.info(
                        "TTS_SYNTH_END|"
                        f"stream={context.stream_id}|"
                        f"conv={context.conversation_id}|"
                        f"source_ids={tuple(context.source_ids)}|"
                        f"segments={len(segments)}|chunks={chunk_index}|"
                        f"pcm_bytes={total_pcm_bytes}|"
                        f"elapsed_ms={elapsed_ms:.1f}|terminal_chunk=True"
                    )
                    if self._dispatcher is not None:
                        self._dispatcher.broadcast(
                            RuntimeEvent.TTS_DONE,
                            {
                                "conversation_id": context.conversation_id,
                                "stream_id": context.stream_id,
                            },
                        )
                    self._completed_streams += 1

        except InterruptedError:
            interrupted = True
            self._log_interrupt_drop(context)
        except TTSTimeoutError as exc:
            if self._stream_interrupted(context):
                interrupted = True
                self._log_interrupt_drop(context)
            else:
                failed = True
                self._emit_tts_failed(
                    context,
                    reason="timeout",
                    detail=str(exc),
                )
        except TTSProviderError as exc:
            if self._stream_interrupted(context):
                interrupted = True
                self._log_interrupt_drop(context)
            else:
                failed = True
                self._emit_tts_failed(
                    context,
                    reason=getattr(exc, "reason", "provider"),
                    detail=str(exc),
                )
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            if self._stream_interrupted(context):
                interrupted = True
                self._log_interrupt_drop(context)
            else:
                failed = True
                logger.error(
                    f"tts stream unexpected error stream={context.stream_id}: {exc}",
                    exc_info=True,
                )
                self._emit_tts_failed(
                    context,
                    reason="unexpected",
                    detail=str(exc),
                )
        finally:
            if interrupted:
                with self._output_lock:
                    self._pending_interrupt = False
            self._clear_active_stream()
            self._set_phase("waiting")

    def _stream_parallel_segments(
        self,
        context: ReplyStreamContext,
        segments: list[str],
        *,
        stream_started_ts: float,
    ) -> None:
        """Stream ordered PCM with up to three Volc Sessions in flight.

        Segment N is played while N+1/N+2 synthesize into private queues.  The
        consumer still emits bytes strictly in source order, so prefetch cannot
        reorder speech.  This removes cloud-generation gaps without creating a
        second logical playback batch.
        """
        end_marker = object()
        window = min(PARALLEL_PREFETCH_WINDOW, len(segments))
        outputs: list[q.Queue] = [q.Queue() for _ in segments]
        threads: dict[int, threading.Thread] = {}
        producer_started = [threading.Event() for _ in segments]
        producer_done = [threading.Event() for _ in segments]
        producer_errors: q.Queue[BaseException] = q.Queue()

        def produce(index: int) -> None:
            session: TTSStreamSession | None = None
            saw_audio = False
            last_audio_ts = 0.0
            try:
                session = self._start_provider_session(context)
                if session is None:
                    raise self._make_provider_error(
                        "Provider start_stream returned no Session",
                        reason="invalid_stream_session",
                    )
                with self._output_lock:
                    self._active_sessions.add(session)
                producer_started[index].set()
                started_ts = time.monotonic()
                self._send_fragment(session, segments[index], context, index + 1)
                session.finish_input()
                finish_ts = time.monotonic()
                logger.info(
                    "TTS_INPUT_FINISH|"
                    f"stream={context.stream_id}|session={session.session_id}|"
                    f"segment={index + 1}/{len(segments)}|"
                    f"chars={len(segments[index])}|ts={finish_ts:.6f}"
                )

                while not self._cancel.cancelled:
                    if self._stream_interrupted(context):
                        session.cancel()
                        return
                    data = session.get_audio(timeout=AUDIO_POLL_SECONDS)
                    if data:
                        outputs[index].put(data)
                        with self._output_lock:
                            self._active_segment_pcm_bytes[index] += len(data)
                        saw_audio = True
                        last_audio_ts = time.monotonic()

                    if session.finished:
                        while True:
                            tail = session.get_audio(timeout=0.0)
                            if not tail:
                                break
                            outputs[index].put(tail)
                            with self._output_lock:
                                self._active_segment_pcm_bytes[index] += len(tail)
                            saw_audio = True
                            last_audio_ts = time.monotonic()
                        break

                    now = time.monotonic()
                    if (
                        saw_audio
                        and last_audio_ts > 0.0
                        and now - last_audio_ts
                        > SESSION_FINISH_IDLE_TIMEOUT_SECONDS
                    ):
                        session.cancel()
                        raise TTSTimeoutError(
                            "TTS prefetched segment stopped producing audio "
                            f"without SessionFinished (segment {index + 1}/"
                            f"{len(segments)})"
                        )
                    if now - finish_ts > SESSION_FINISH_HARD_TIMEOUT_SECONDS:
                        session.cancel()
                        raise TTSTimeoutError(
                            "TTS prefetched segment exceeded hard timeout "
                            f"(segment {index + 1}/{len(segments)})"
                        )
                    if not saw_audio and now - started_ts > FIRST_AUDIO_TIMEOUT_SECONDS:
                        session.cancel()
                        raise TTSTimeoutError(
                            "No first PCM within "
                            f"{FIRST_AUDIO_TIMEOUT_SECONDS}s for prefetched "
                            f"segment {index + 1}/{len(segments)}"
                        )

                if not saw_audio and not self._stream_interrupted(context):
                    raise self._make_provider_error(
                        "Provider completed a prefetched segment without PCM",
                        reason="empty_audio",
                    )
                if saw_audio:
                    logger.info(
                        "TTS_SEGMENT_DONE|"
                        f"stream={context.stream_id}|session={session.session_id}|"
                        f"segment={index + 1}/{len(segments)}|"
                        f"chars={len(segments[index])}|prefetched=True"
                    )
            except BaseException as exc:
                outputs[index].put(exc)
                producer_errors.put(exc)
            finally:
                producer_started[index].set()
                if session is not None:
                    with self._output_lock:
                        self._active_sessions.discard(session)
                outputs[index].put(end_marker)
                producer_done[index].set()

        def start(index: int) -> None:
            thread = threading.Thread(
                target=produce,
                args=(index,),
                name=f"TTSPrefetch-{index + 1}",
                daemon=True,
            )
            threads[index] = thread
            thread.start()

        for index in range(window):
            start(index)

        def wait_for_initial_window() -> None:
            # Establish the whole initial window before reacting to an early
            # sibling failure.  Otherwise a fast failure can race a thread that
            # has not registered its Session yet, leaving it uncancelled.
            while not all(
                producer_started[index].is_set() for index in range(window)
            ):
                if self._stream_interrupted(context) or self._cancel.cancelled:
                    raise InterruptedError("TTS reply interrupted")
                time.sleep(AUDIO_POLL_SECONDS)

            # Do not open the speaker from segment 1 while segments 2/3 are
            # still being generated.  This turns prefetch into a real jitter
            # buffer instead of merely three concurrent requests.
            while not all(
                producer_done[index].is_set() for index in range(window)
            ):
                if self._stream_interrupted(context) or self._cancel.cancelled:
                    raise InterruptedError("TTS reply interrupted")
                try:
                    raise producer_errors.get_nowait()
                except q.Empty:
                    time.sleep(AUDIO_POLL_SECONDS)

            try:
                raise producer_errors.get_nowait()
            except q.Empty:
                pass

        started = False
        chunk_index = 0
        total_pcm_bytes = 0
        initial_buffer: list[bytes] = []
        initial_buffer_bytes = 0

        def emit_data(data: bytes) -> None:
            nonlocal started, chunk_index, total_pcm_bytes
            if not started:
                started = True
                first_pcm_ts = time.monotonic()
                logger.info(
                    "TTS_FIRST_PCM|"
                    f"stream={context.stream_id}|"
                    f"conv={context.conversation_id}|"
                    f"source_ids={tuple(context.source_ids)}|"
                    f"latency_ms="
                    f"{(first_pcm_ts-stream_started_ts)*1000:.1f}|"
                    f"bytes={len(data)}|prefetch_window={window}|"
                    "startup_buffer=first_segment_complete"
                )
                if self._dispatcher is not None:
                    self._dispatcher.broadcast(
                        RuntimeEvent.TTS_STARTED,
                        {
                            "conversation_id": context.conversation_id,
                            "stream_id": context.stream_id,
                        },
                    )
            result = self._put_chunk_if_current(
                context,
                PCMChunk(
                    data=data,
                    conversation_id=context.conversation_id,
                    sentence_id=context.first_sentence_id,
                    chunk_index=chunk_index,
                    is_last=False,
                ),
            )
            if result == "interrupt":
                raise InterruptedError("TTS reply interrupted")
            if result == "full":
                raise self._make_provider_error(
                    "PCMQueue is full", reason="pcm_queue_full"
                )
            chunk_index += 1
            total_pcm_bytes += len(data)

        try:
            wait_for_initial_window()
            for index in range(len(segments)):
                while True:
                    if self._stream_interrupted(context):
                        self._log_interrupt_drop(context)
                        return
                    try:
                        item = outputs[index].get(timeout=AUDIO_POLL_SECONDS)
                    except q.Empty:
                        continue
                    if item is end_marker:
                        if index == 0 and initial_buffer:
                            for buffered in initial_buffer:
                                emit_data(buffered)
                            initial_buffer.clear()
                        break
                    if isinstance(item, BaseException):
                        if self._stream_interrupted(context):
                            self._log_interrupt_drop(context)
                            return
                        raise item

                    data = item
                    if index == 0 and not started:
                        initial_buffer.append(data)
                        initial_buffer_bytes += len(data)
                        continue
                    emit_data(data)

                next_index = index + window
                if next_index < len(segments):
                    start(next_index)

            terminal_result = self._put_terminal_if_current(
                context, chunk_index=chunk_index
            )
            if terminal_result != "ok":
                if terminal_result == "interrupt":
                    self._log_interrupt_drop(context)
                    return
                raise self._make_provider_error(
                    "PCMQueue full while writing final EOS",
                    reason="terminal_pcm_queue_full",
                )
            elapsed_ms = (time.monotonic() - stream_started_ts) * 1000
            logger.info(
                "TTS_SYNTH_END|"
                f"stream={context.stream_id}|conv={context.conversation_id}|"
                f"source_ids={tuple(context.source_ids)}|"
                f"segments={len(segments)}|chunks={chunk_index}|"
                f"pcm_bytes={total_pcm_bytes}|elapsed_ms={elapsed_ms:.1f}|"
                "terminal_chunk=True|parallel_prefetch=True"
            )
            if self._dispatcher is not None:
                self._dispatcher.broadcast(
                    RuntimeEvent.TTS_DONE,
                    {
                        "conversation_id": context.conversation_id,
                        "stream_id": context.stream_id,
                    },
                )
            self._completed_streams += 1
        except InterruptedError:
            self._log_interrupt_drop(context)
            return
        finally:
            # A producer can fail while sibling prefetch Sessions are still
            # blocked in get_audio().  Always cancel whatever remains active;
            # on the success path every producer has already removed itself,
            # while on failure this prevents orphaned daemon threads/Sessions
            # from surviving into the next logical reply.
            with self._output_lock:
                sessions = list(self._active_sessions)
            for session in sessions:
                session.cancel()
            for thread in threads.values():
                thread.join(timeout=1.0)

    def _collect_complete_reply(
        self,
        first: Sentence,
        context: ReplyStreamContext,
    ) -> list[Sentence]:
        """Collect exactly one reply and require its explicit ``is_last``."""
        sentences = [first]
        previous = first
        deadline = time.monotonic() + REPLY_SENTENCE_GAP_TIMEOUT_SECONDS
        while not previous.is_last:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise self._make_provider_error(
                    "Timed out waiting for is_last=True",
                    reason="reply_input_timeout",
                )
            sentence = self._get_next_sentence(timeout=min(0.05, remaining))
            if sentence is None:
                continue
            starts_new_reply = (
                sentence.conversation_id != context.conversation_id
                or sentence.sentence_id <= previous.sentence_id
            )
            if starts_new_reply:
                self._prefetched_sentence = sentence
                raise self._make_provider_error(
                    "Reply ended without is_last=True", reason="missing_is_last"
                )
            sentences.append(sentence)
            previous = sentence
            deadline = time.monotonic() + REPLY_SENTENCE_GAP_TIMEOUT_SECONDS
            context.source_ids.append(sentence.sentence_id)
            context.total_chars += len(sentence.text or "")
            context.interruptible = (
                context.interruptible and bool(sentence.interruptible)
            )
            with self._output_lock:
                self._active_interruptible = context.interruptible
            self._total_sentences += 1
            self._set_current_context(context)
        return sentences

    @staticmethod
    def _build_bounded_segments(sentences: list[Sentence]) -> list[str]:
        buffer = _TextFragmentBuffer()
        segments: list[str] = []
        for sentence in sentences:
            segments.extend(buffer.add(sentence.text))
        tail = buffer.flush()
        if tail:
            segments.append(tail)
        segments = [segment for segment in segments if segment]
        if len(segments) > 1 and len(segments[0]) > FIRST_SEGMENT_MAX_CHARS:
            first = segments.pop(0)
            cut = FIRST_SEGMENT_MAX_CHARS
            # Prefer a natural boundary near the target, while retaining a
            # hard ceiling for unpunctuated model output.
            for mark in (
                "。", "！", "？", "；", "，", "、", "：",
                ". ", "! ", "? ", "; ", ", ", ": ",
            ):
                pos = first.rfind(mark, TEXT_FRAGMENT_MIN_SPLIT_CHARS, cut + 1)
                if pos >= TEXT_FRAGMENT_MIN_SPLIT_CHARS:
                    cut = pos + len(mark)
                    break
            segments[0:0] = [first[:cut].strip(), first[cut:].strip()]
        return [segment for segment in segments if segment]

    def _send_first_sentence(
        self,
        session: TTSStreamSession,
        sentence: Sentence,
        context: ReplyStreamContext,
        fragment_seq: int,
    ) -> int:
        # First semantic unit is sent immediately. No 40-char wait is imposed on
        # short replies.
        fragments = _split_natural_text(sentence.text)
        for fragment in fragments:
            fragment_seq += 1
            self._send_fragment(session, fragment, context, fragment_seq)
        return fragment_seq

    @staticmethod
    def _send_fragment(
        session: TTSStreamSession,
        text: str,
        context: ReplyStreamContext,
        fragment_seq: int,
    ) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        session.send_text(clean)
        logger.info(
            "TTS_TEXT_FRAGMENT|"
            f"stream={context.stream_id}|session={session.session_id}|"
            f"seq={fragment_seq}|chars={len(clean)}|"
            f"source_ids={tuple(context.source_ids)}|"
            f"ts={time.monotonic():.6f}"
        )

    # ── Output fence / terminal events ────────────────────────

    def _put_chunk_if_current(
        self,
        context: ReplyStreamContext,
        chunk: PCMChunk,
    ) -> str:
        with self._output_lock:
            if (
                context.interruptible
                and self._output_epoch != context.epoch
            ):
                return "interrupt"
            try:
                PCMQueue.put_nowait(chunk)
            except q.Full:
                return "full"
            return "ok"

    def _put_terminal_if_current(
        self,
        context: ReplyStreamContext,
        *,
        chunk_index: int,
    ) -> str:
        terminal = PCMChunk(
            data=b"",
            conversation_id=context.conversation_id,
            sentence_id=context.first_sentence_id,
            chunk_index=chunk_index,
            is_last=True,
        )
        return self._put_chunk_if_current(context, terminal)

    def _emit_tts_failed(
        self,
        context: ReplyStreamContext,
        *,
        reason: str,
        detail: str = "",
        put_terminal: bool = True,
    ) -> None:
        logger.error(
            "TTS_FAILED|"
            f"stream={context.stream_id}|conv={context.conversation_id}|"
            f"source_ids={tuple(context.source_ids)}|"
            f"reason={reason}|detail={detail}"
        )
        if self._dispatcher is not None:
            # A failed later segment may leave already-buffered partial speech.
            # Flush it before Controller re-arms LISTENING; otherwise Jarvis
            # can keep speaking a known-incomplete answer into its own mic.
            self._dispatcher.broadcast(
                RuntimeEvent.FLUSH_PCM,
                {
                    "conversation_id": context.conversation_id,
                    "stream_id": context.stream_id,
                    "reason": reason,
                },
            )
            self._dispatcher.broadcast(
                RuntimeEvent.TTS_FAILED,
                {
                    "conversation_id": context.conversation_id,
                    "stream_id": context.stream_id,
                    "reason": reason,
                },
            )
        if put_terminal and self._dispatcher is None:
            result = self._put_terminal_if_current(context, chunk_index=0)
            if result == "full":
                logger.error(
                    "TTS_DROP|reason=terminal_pcm_queue_full|"
                    f"stream={context.stream_id}|conv={context.conversation_id}"
                )

    @staticmethod
    def _make_provider_error(message: str, *, reason: str) -> TTSProviderError:
        try:
            return TTSProviderError(message, reason=reason)
        except TypeError:
            exc = TTSProviderError(message)
            try:
                setattr(exc, "reason", reason)
            except Exception:
                pass
            return exc

    # ── Interrupt / active stream ─────────────────────────────

    def _stream_interrupted(self, context: ReplyStreamContext) -> bool:
        with self._output_lock:
            return (
                context.interruptible
                and self._output_epoch != context.epoch
            )

    def _log_interrupt_drop(self, context: ReplyStreamContext) -> None:
        with self._output_lock:
            current_epoch = self._output_epoch
        logger.info(
            "BARGE_INTERRUPT_MARK|"
            f"stream={context.stream_id}|"
            f"source_ids={tuple(context.source_ids)}|"
            f"stream_epoch={context.epoch}|current_epoch={current_epoch}|"
            f"ts={time.monotonic():.6f}"
        )
        logger.info(
            "TTS_DROP|reason=interrupt|"
            f"stream={context.stream_id}|conv={context.conversation_id}|"
            f"source_ids={tuple(context.source_ids)}"
        )

    def _clear_active_stream(self) -> None:
        with self._output_lock:
            self._active_epoch = None
            self._active_interruptible = True
            self._active_session = None
            self._active_sessions.clear()
            self._pending_interrupt = False
            self._active_segments = []
            self._active_segment_pcm_bytes = []
        with self._meta_lock:
            self._current_stream_id = ""
            self._current_conversation_id = ""
            self._current_sentence_ids = ()

    def _check_interrupt(self) -> bool:
        """Compatibility method: explicit RuntimeEvent.INTERRUPT only."""
        with self._output_lock:
            return self._pending_interrupt

    # ── Observability ─────────────────────────────────────────

    def _set_phase(self, phase: str) -> None:
        with self._meta_lock:
            if self._phase != phase:
                self._phase = phase
                self._phase_since = time.monotonic()

    def _set_current_context(self, context: ReplyStreamContext) -> None:
        with self._meta_lock:
            self._current_stream_id = context.stream_id
            self._current_conversation_id = context.conversation_id
            self._current_sentence_ids = tuple(context.source_ids)

    def _heartbeat_loop(self) -> None:
        while (
            not self._heartbeat_stop.wait(HEARTBEAT_INTERVAL_SECONDS)
            and not self._cancel.cancelled
        ):
            now = time.monotonic()
            queue_size = SentenceQueue.qsize()
            with self._meta_lock:
                phase = self._phase
                phase_since = self._phase_since
                stream_id = self._current_stream_id
                conv_id = self._current_conversation_id
                source_ids = self._current_sentence_ids
                last_dequeue_ts = self._last_dequeue_ts
                last_stall_log_ts = self._last_stall_log_ts
            with self._output_lock:
                epoch = self._output_epoch
                active_epoch = self._active_epoch
                pending_interrupt = self._pending_interrupt
                session = self._active_session

            phase_age = now - phase_since
            dequeue_age = (
                now - last_dequeue_ts if last_dequeue_ts > 0 else -1.0
            )
            logger.info(
                "TTS_WORKER_HEARTBEAT|"
                f"alive={self.running}|phase={phase}|"
                f"phase_age_s={phase_age:.3f}|q={queue_size}|"
                f"stream={stream_id}|conv={conv_id}|"
                f"source_ids={source_ids}|epoch={epoch}|"
                f"active_epoch={active_epoch}|"
                f"session_finished="
                f"{getattr(session, 'finished', None) if session else None}|"
                f"pending_interrupt={pending_interrupt}|"
                f"last_dequeue_age_s={dequeue_age:.3f}"
            )

            stalled = (
                phase == "waiting"
                and queue_size > 0
                and phase_age >= QUEUE_STALL_THRESHOLD_SECONDS
                and now - last_stall_log_ts
                >= QUEUE_STALL_THRESHOLD_SECONDS
            )
            if stalled:
                logger.error(
                    "TTS_QUEUE_STALLED|reason=queue_not_consumed|"
                    f"phase={phase}|q={queue_size}|"
                    f"phase_age_s={phase_age:.3f}|conv={conv_id}|"
                    f"source_ids={source_ids}"
                )
                with self._meta_lock:
                    self._last_stall_log_ts = now
