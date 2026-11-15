"""
worker.py — ASR 工作线程
AudioQueue → ASRProvider(volc/sensevoice) → TextQueue
"""
import os as _os
import threading
import queue as q
from asr.providers import get_provider, ASRProvider
from utils.payloads import AudioSegment, CancellationToken
from utils.queues import AudioQueue, TextQueue
from utils.logger import get_logger
from runtime.control_dispatcher import ControlListener
from utils.payloads import RuntimeEvent

logger = get_logger("asr")


class ASRWorker(ControlListener):
    """ASR Worker — 消费 AudioSegment，产出 RecognizedText"""

    def __init__(self, cancel_token: CancellationToken | None = None):
        self._cancel = cancel_token or CancellationToken()
        self._engine: ASRProvider | None = None
        self._thread: threading.Thread | None = None
        self._total_segments = 0
        self._processing = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def total_segments(self) -> int:
        return self._total_segments

    @property
    def processing(self) -> bool:
        return self._processing

    def on_control_event(self, event, payload=None):
        if event == RuntimeEvent.SHUTDOWN:
            self._cancel.cancel()
            logger.info("asr: SHUTDOWN via Dispatcher")

    def start(self):
        if self.running:
            return
        self._engine = get_provider()
        self._engine.load()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        logger.info(f"asr worker started (provider={self._engine.name})")

    def _worker(self):
        while not self._cancel.cancelled:
            try:
                seg: AudioSegment = AudioQueue.get(timeout=0.5)
            except q.Empty:
                continue
            except Exception as _e:
                import traceback
                logger.error(f"asr AudioQueue.get() crashed: {_e}")
                traceback.print_exc()
                continue

            if self._cancel.cancelled:
                break

            self._total_segments += 1
            logger.info(f"asr got segment #{self._total_segments}")

            # VOICE_BASELINE 链路日志：ASR_INPUT（与 VAD_SEGMENT 的 sha1 核对，防 payload 串线）
            if _os.environ.get("JARVIS_VOICE_BASELINE") == "1":
                import hashlib as _hashlib
                _sha = _hashlib.sha1(seg.pcm).hexdigest()[:8]
                logger.info(f"[ASR_INPUT] id={seg.conversation_id[:8] if seg.conversation_id else '?'} "
                            f"nbytes={len(seg.pcm)} sha1={_sha}")

            try:
                self._processing = True
                # 裸 PCM16 直接喂 Provider（SenseVoice 内部转 WAV，火山接 sauc 协议）
                text = self._engine.transcribe(seg.pcm, segment_id=str(self._total_segments))
                if text:
                    from utils.payloads import RecognizedText
                    rtext = RecognizedText(
                        text=text,
                        timestamp=seg.end_time,
                        conversation_id=seg.conversation_id,
                        barge_candidate=seg.barge_candidate,
                    )
                    TextQueue.put(rtext)
                    logger.info(f"asr: \"{text[:40]}\" (conv={seg.conversation_id[:8] if seg.conversation_id else '?'})")
                else:
                    logger.info("asr: transcribe returned empty text -> skipping segment")
            except Exception as _e2:
                import traceback
                logger.error(f"asr transcribe crashed: {_e2}")
                traceback.print_exc()
                continue
            finally:
                self._processing = False

        logger.info(f"asr worker stopped (segments: {self._total_segments})")

    def stop(self):
        self._cancel.cancel()
        if self._thread:
            self._thread.join(timeout=3.0)
        logger.info(f"asr worker stopped (segments: {self._total_segments})")
