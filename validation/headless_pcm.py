"""Validation-only FIFO/EOS sink; discards PCM and never proves speaker playback."""

import queue
import threading

from utils.payloads import RuntimeEvent


class HeadlessPCMConsumer:
    """Consume actual Worker PCM without importing audio or hardware libraries."""

    def __init__(self, dispatcher, pcm_queue):
        self._dispatcher = dispatcher
        self._queue = pcm_queue
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._batch = None
        self._batch_bytes = 0
        self._consumed_bytes = 0
        self._completed = 0
        self._rejected_terminals = 0
        self._mismatched_chunks = 0
        self._flushed_chunks = 0
        self._error = ""

    def start(self):
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("Headless PCM consumer may only be started once")
            self._thread = threading.Thread(
                target=self._run, name="HeadlessPCMConsumer", daemon=True,
            )
            self._thread.start()

    def stop(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
            if thread.is_alive():
                raise RuntimeError("Headless PCM consumer did not stop")

    @property
    def is_idle(self):
        with self._lock:
            return self._batch is None and self._queue.empty() and not self._error

    def snapshot(self):
        with self._lock:
            return {
                "mode": "headless_discard",
                "consumed_pcm_bytes": self._consumed_bytes,
                "completed_batches": self._completed,
                "rejected_terminals": self._rejected_terminals,
                "mismatched_chunks": self._mismatched_chunks,
                "flushed_chunks": self._flushed_chunks,
                "batch_open": self._batch is not None,
                "queue_size": self._queue.qsize(),
                "thread_alive": self._thread is not None and self._thread.is_alive(),
                "stop_requested": self._stop.is_set(),
                "error": self._error,
            }

    def on_control_event(self, event, payload=None):
        if event in (RuntimeEvent.INTERRUPT, RuntimeEvent.FLUSH_PCM,
                     RuntimeEvent.TTS_FAILED):
            # Also serialized against dequeue and the nested completion broadcast.
            with self._lock:
                self._batch = None
                self._batch_bytes = 0
                while True:
                    try:
                        self._queue.get_nowait()
                        self._queue.task_done()
                        self._flushed_chunks += 1
                    except queue.Empty:
                        break
        elif event == RuntimeEvent.SHUTDOWN:
            self.stop()

    def _run(self):
        try:
            while not self._stop.is_set():
                with self._lock:
                    try:
                        chunk = self._queue.get_nowait()
                    except queue.Empty:
                        chunk = None
                    if chunk is not None:
                        try:
                            self._consume(chunk)
                        finally:
                            self._queue.task_done()
                if chunk is None:
                    self._stop.wait(0.01)
        except Exception as exc:
            with self._lock:
                self._error = repr(exc)
            self._stop.set()

    def _consume(self, chunk):
        # Worker stamps every data block and its final EOS with first_sentence_id.
        key = (chunk.conversation_id, chunk.sentence_id)
        data = chunk.data
        terminal = bool(chunk.is_last or getattr(chunk, "eos", False))
        if data:
            self._consumed_bytes += len(data)
            if self._batch is None:
                self._batch = key
            if self._batch != key:
                self._mismatched_chunks += 1
                return
            self._batch_bytes += len(data)
        if terminal:
            if self._batch != key or not self._batch_bytes:
                self._rejected_terminals += 1
                return
            payload = {
                "conversation_id": key[0], "sentence_id": key[1],
                "headless": True, "sink": "discard",
                "consumed_pcm_bytes": self._batch_bytes,
            }
            self._batch = None
            self._batch_bytes = 0
            self._completed += 1
            self._dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, payload)
