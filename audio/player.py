"""PCM Player with an explicit final-EOS playback barrier.

PLAYBACK_DONE is emitted only after:
1. at least one non-empty PCM block opened the current logical batch;
2. the batch's final empty PCMChunk(is_last/eos=True) was consumed from FIFO;
3. the output callback consumed the final byte from the local cache.

A transient PCMQueue/cache gap while TTS is still producing is never treated as
completion. Audio callbacks remain nonblocking.
"""
from __future__ import annotations

import queue as q
import threading
import time

import numpy as np
import sounddevice as sd

from config import PCM_BLOCKSIZE, PCM_SR
from utils.logger import get_logger
from utils.payloads import CancellationToken, PCMChunk, RuntimeEvent
from utils.queues import PCMQueue


logger = get_logger("player")

MONITOR_INTERVAL_SECONDS = 0.01
CONSUMER_IDLE_SECONDS = 0.005
STREAM_GAP_LOG_INTERVAL_SECONDS = 1.0
RENDER_DRAIN_MARGIN_SECONDS = 0.01


class PCMPlayer:
    """PCMQueue -> sounddevice.OutputStream.

    Constructor parameters are intentionally backwards-compatible with the
    project's existing dependency injection. Unknown keyword arguments are
    accepted and ignored so the file can replace older Player revisions without
    changing unrelated wiring.
    """

    def __init__(
        self,
        cancel_token: CancellationToken | None = None,
        dispatcher=None,
        device_name=None,
        device_index=None,
        playback_buffer=None,
        sample_rate: int = PCM_SR,
        blocksize: int = PCM_BLOCKSIZE,
        **_ignored,
    ) -> None:
        self._cancel = cancel_token or CancellationToken()
        self._dispatcher = dispatcher
        self._device_name = device_name
        self._device_index = device_index
        self._playback_buffer = playback_buffer
        self._sample_rate = int(sample_rate)
        self._blocksize = int(blocksize)

        self._stop_event = threading.Event()
        self._stream = None
        self._consumer_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None

        self._cache = bytearray()
        self._cache_lock = threading.Lock()

        self._state_lock = threading.Lock()
        self._batch_open = False
        self._batch_eos_seen = False
        self._playback_done_emitted = False
        self._pause_dequeue_after_eos = False
        self._active_conversation_id = ""
        self._active_sentence_id = -1
        self._render_until = 0.0
        self._last_stream_gap_log_ts = 0.0

        self._chunks_consumed = 0
        self._bytes_rendered = 0
        self._batch_rendered_start = 0

    # ── Lifecycle ─────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return (
            self._stream is not None
            and bool(getattr(self._stream, "active", False))
            and not self._stop_event.is_set()
        )

    @property
    def is_playing(self) -> bool:
        """Informational only. Never used as the completion condition."""
        return self._cache_size() > 0 or not PCMQueue.empty()

    @property
    def is_batch_idle(self) -> bool:
        """旧播放 batch 已完全关闭，可安全接受新的主动播报。"""
        with self._state_lock:
            batch_open = self._batch_open
        return not batch_open and self._cache_size() == 0 and PCMQueue.empty()

    def start(self) -> None:
        if self.running:
            return

        self._stop_event.clear()
        device = (
            self._device_index
            if self._device_index is not None
            else self._device_name
        )

        self._consumer_thread = threading.Thread(
            target=self._pcm_consumer_loop,
            name="PCMPlayerConsumer",
            daemon=True,
        )
        self._monitor_thread = threading.Thread(
            target=self._monitor,
            name="PCMPlayerMonitor",
            daemon=True,
        )
        self._consumer_thread.start()
        self._monitor_thread.start()

        self._stream = sd.OutputStream(
            samplerate=self._sample_rate,
            blocksize=self._blocksize,
            channels=1,
            dtype="int16",
            device=device,
            callback=self._audio_callback,
        )
        self._stream.start()
        logger.info(
            "player started|"
            f"sr={self._sample_rate}|blocksize={self._blocksize}|"
            f"device={device!r}"
        )

    def stop(self) -> None:
        self._stop_event.set()
        self._cancel.cancel()

        if self._stream is not None:
            try:
                self._stream.stop()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

        if self._consumer_thread is not None:
            self._consumer_thread.join(timeout=1.0)
        if self._monitor_thread is not None:
            self._monitor_thread.join(timeout=1.0)

        self.flush_queue(clear_reference=True)
        self._reset_playback_batch_state(reason="stop")
        logger.info(
            "player stopped|"
            f"chunks={self._chunks_consumed}|bytes_rendered={self._bytes_rendered}"
        )

    # ── Control plane ─────────────────────────────────────────

    def on_control_event(self, event, payload=None) -> None:
        if event in (RuntimeEvent.INTERRUPT, RuntimeEvent.FLUSH_PCM):
            reason = (
                "interrupt"
                if event == RuntimeEvent.INTERRUPT
                else "flush_pcm"
            )
            if event == RuntimeEvent.INTERRUPT and payload is not None:
                payload["played_pcm_bytes"] = max(
                    0, self._bytes_rendered - self._batch_rendered_start
                )
            stats = self.flush_queue(clear_reference=True)
            self._reset_playback_batch_state(reason=reason)

            if event == RuntimeEvent.INTERRUPT:
                logger.info(
                    "PLAYER_INTERRUPT_FLUSH|"
                    f"conv={(payload or {}).get('conversation_id', '?')}|"
                    f"pcm_chunks={stats['pcm_chunks']}|"
                    f"cache_bytes={stats['cache_bytes']}|"
                    f"ts={time.monotonic():.6f}"
                )
            else:
                logger.info(
                    "PLAYER_FLUSH_PCM|"
                    f"pcm_chunks={stats['pcm_chunks']}|"
                    f"cache_bytes={stats['cache_bytes']}"
                )
            return

        if event == RuntimeEvent.SHUTDOWN:
            self.stop()

    def flush_queue(self, *, clear_reference: bool = True) -> dict[str, int]:
        cleared_chunks = 0
        while True:
            try:
                PCMQueue.get_nowait()
                cleared_chunks += 1
            except q.Empty:
                break

        with self._cache_lock:
            cache_bytes = len(self._cache)
            self._cache.clear()

        if clear_reference and self._playback_buffer is not None:
            try:
                self._playback_buffer.clear()
            except Exception as exc:
                logger.warning(f"playback buffer clear failed: {exc}")

        with self._state_lock:
            self._render_until = 0.0

        return {
            "pcm_chunks": cleared_chunks,
            "cache_bytes": cache_bytes,
        }

    # ── Data plane: queue consumer ────────────────────────────

    def _pcm_consumer_loop(self) -> None:
        while not self._stop_event.is_set() and not self._cancel.cancelled:
            with self._state_lock:
                paused = self._pause_dequeue_after_eos

            if paused:
                # Do not mix the next logical reply into the current batch's
                # final cache drain.
                time.sleep(CONSUMER_IDLE_SECONDS)
                continue

            try:
                chunk: PCMChunk = PCMQueue.get(timeout=0.05)
            except q.Empty:
                continue
            except Exception as exc:
                logger.error(f"PLAYER_PCM_GET_FAILED|detail={exc}")
                time.sleep(0.05)
                continue

            try:
                self._ingest_pcm_chunk(chunk)
                self._chunks_consumed += 1
            except Exception as exc:
                logger.error(
                    f"PLAYER_INGEST_FAILED|detail={exc}",
                    exc_info=True,
                )

    def _ingest_pcm_chunk(self, chunk: PCMChunk) -> None:
        terminal = bool(
            getattr(chunk, "is_last", False)
            or getattr(chunk, "eos", False)
        )
        data = bytes(chunk.data or b"")

        if data:
            opened = False
            with self._state_lock:
                if not self._batch_open:
                    self._batch_open = True
                    self._batch_eos_seen = False
                    self._playback_done_emitted = False
                    self._pause_dequeue_after_eos = False
                    self._active_conversation_id = chunk.conversation_id
                    self._active_sentence_id = chunk.sentence_id
                    self._batch_rendered_start = self._bytes_rendered
                    self._render_until = 0.0
                    self._last_stream_gap_log_ts = 0.0
                    opened = True

            if opened:
                logger.info(
                    "PLAYER_BATCH_OPEN|"
                    f"conv={chunk.conversation_id}|"
                    f"sent={chunk.sentence_id}|"
                    f"ts={time.monotonic():.6f}"
                )

            with self._cache_lock:
                self._cache.extend(data)

            if self._playback_buffer is not None:
                # Resampling/reference generation stays outside the audio callback.
                self._playback_buffer.append_tts(data)

        if terminal:
            cache_bytes = self._cache_size()
            with self._state_lock:
                if self._batch_open:
                    self._batch_eos_seen = True
                    self._pause_dequeue_after_eos = True
                    conv_id = self._active_conversation_id
                    sent_id = self._active_sentence_id
                    valid = True
                else:
                    conv_id = chunk.conversation_id
                    sent_id = chunk.sentence_id
                    valid = False

            if valid:
                logger.info(
                    "PLAYER_BATCH_EOS|"
                    f"conv={conv_id}|sent={sent_id}|"
                    f"cache_bytes={cache_bytes}|q={PCMQueue.qsize()}|"
                    f"ts={time.monotonic():.6f}"
                )
            else:
                # A failed TTS may produce only an empty terminal marker. TTS_FAILED
                # owns recovery; do not fabricate a normal PLAYBACK_DONE.
                logger.info(
                    "PLAYER_EMPTY_TERMINAL|"
                    f"conv={conv_id}|sent={sent_id}|"
                    f"ts={time.monotonic():.6f}"
                )

    # ── Nonblocking output callback ───────────────────────────

    def _audio_callback(self, outdata, frames, time_info, _status) -> None:
        """Copy bytes only; never queue.get, log, sleep, or block."""
        outdata.fill(0)
        needed = int(frames) * 2  # mono int16
        consumed = b""

        if not self._cache_lock.acquire(blocking=False):
            return
        try:
            available = min(needed, len(self._cache))
            # Keep samples aligned to int16.
            available -= available % 2
            if available > 0:
                consumed = bytes(self._cache[:available])
                consumed_frames = len(consumed) // 2

                # Publish the render deadline before making cache length zero.
                # The monitor obtains _cache_lock when reading cache size, so it
                # cannot observe an empty cache with a stale render deadline.
                dac_delay = 0.0
                try:
                    if isinstance(time_info, dict):
                        dac_time = float(time_info.get("outputBufferDacTime", 0.0))
                        current_time = float(time_info.get("currentTime", 0.0))
                    else:
                        dac_time = float(time_info.outputBufferDacTime)
                        current_time = float(time_info.currentTime)
                    dac_delay = max(0.0, dac_time - current_time)
                except Exception:
                    dac_delay = 0.0

                self._render_until = max(
                    self._render_until,
                    time.monotonic()
                    + dac_delay
                    + consumed_frames / self._sample_rate,
                )
                del self._cache[:available]
        finally:
            self._cache_lock.release()

        if consumed:
            samples = np.frombuffer(consumed, dtype=np.int16)
            flat = outdata.reshape(-1)
            flat[: len(samples)] = samples
            self._bytes_rendered += len(consumed)

            if self._playback_buffer is not None:
                # This is the actual amount of TTS audio consumed, not the full
                # callback block including zero-fill.
                self._playback_buffer.on_render_bytes(len(consumed))

    # ── EOS barrier monitor ───────────────────────────────────

    def _monitor(self) -> None:
        while not self._stop_event.is_set() and not self._cancel.cancelled:
            now = time.monotonic()
            cache_bytes = self._cache_size()
            payload = None
            stream_gap_log = None

            with self._state_lock:
                stream_gap = (
                    self._batch_open
                    and not self._batch_eos_seen
                    and cache_bytes == 0
                    and PCMQueue.empty()
                )
                if (
                    stream_gap
                    and now - self._last_stream_gap_log_ts
                    >= STREAM_GAP_LOG_INTERVAL_SECONDS
                ):
                    self._last_stream_gap_log_ts = now
                    stream_gap_log = (
                        self._active_conversation_id,
                        self._active_sentence_id,
                    )

                drained = now >= (
                    self._render_until + RENDER_DRAIN_MARGIN_SECONDS
                )
                ready = (
                    self._batch_open
                    and self._batch_eos_seen
                    and cache_bytes == 0
                    and drained
                    and not self._playback_done_emitted
                )
                if ready:
                    self._playback_done_emitted = True
                    payload = {
                        "conversation_id": self._active_conversation_id,
                        "sentence_id": self._active_sentence_id,
                    }

            if stream_gap_log is not None:
                logger.info(
                    "PLAYER_STREAM_GAP|"
                    f"conv={stream_gap_log[0]}|sent={stream_gap_log[1]}|"
                    "waiting_for_final_eos=True|"
                    f"ts={now:.6f}"
                )

            if payload is not None:
                logger.info(
                    "PLAYBACK_DONE_GATE|"
                    f"conv={payload['conversation_id']}|"
                    f"sent={payload['sentence_id']}|"
                    "eos_seen=True|cache_bytes=0|"
                    f"q={PCMQueue.qsize()}|ts={time.monotonic():.6f}"
                )

                if self._dispatcher is not None:
                    self._dispatcher.broadcast(
                        RuntimeEvent.PLAYBACK_DONE,
                        payload,
                    )

                self._reset_playback_batch_state(reason="playback_done")

            time.sleep(MONITOR_INTERVAL_SECONDS)

    def _reset_playback_batch_state(self, *, reason: str) -> None:
        with self._state_lock:
            old_conv = self._active_conversation_id
            old_sent = self._active_sentence_id
            self._batch_open = False
            self._batch_eos_seen = False
            self._playback_done_emitted = False
            self._pause_dequeue_after_eos = False
            self._active_conversation_id = ""
            self._active_sentence_id = -1
            self._batch_rendered_start = self._bytes_rendered
            self._render_until = 0.0
            self._last_stream_gap_log_ts = 0.0

        logger.info(
            "PLAYER_BATCH_RESET|"
            f"reason={reason}|conv={old_conv}|sent={old_sent}|"
            f"ts={time.monotonic():.6f}"
        )

    def _cache_size(self) -> int:
        with self._cache_lock:
            return len(self._cache)
