"""
worker.py — LLM/Brain Worker (Milestone 6E)
TextQueue → DeepSeek SSE → SentenceQueue
"""
import threading
import queue as q
from llm.deepseek import DeepSeekEngine
from config import SYSTEM_PROMPT
from utils.payloads import CancellationToken, RecognizedText, Sentence
from utils.queues import TextQueue, SentenceQueue
from utils.logger import get_logger
from runtime.control_dispatcher import ControlListener
from utils.payloads import RuntimeEvent

logger = get_logger("brain")


class BrainWorker(ControlListener):
    """Brain Worker — 消费 RecognizedText，产出 Sentence"""

    def __init__(self, cancel_token: CancellationToken | None = None):
        self._cancel = cancel_token or CancellationToken()
        self._engine: DeepSeekEngine | None = None
        self._thread: threading.Thread | None = None
        self._total_turns = 0
        self._sentence_id = 0

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def total_turns(self) -> int:
        return self._total_turns

    def on_control_event(self, event, payload=None):
        if event == RuntimeEvent.SHUTDOWN:
            self._cancel.cancel()
            logger.info("brain: SHUTDOWN via Dispatcher")
        elif event == RuntimeEvent.INTERRUPT:
            # 清空 TextQueue 中未处理的输入
            cleared = 0
            while True:
                try:
                    TextQueue.get_nowait()
                    cleared += 1
                except q.Empty:
                    break
            if cleared:
                logger.info(f"brain: INTERRUPT cleared {cleared} pending texts")

    def start(self):
        if self.running:
            return
        self._engine = DeepSeekEngine()
        self._engine.reset(SYSTEM_PROMPT)
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        logger.info("brain worker started")

    def _worker(self):
        while not self._cancel.cancelled:
            try:
                rtext: RecognizedText = TextQueue.get(timeout=0.5)
            except q.Empty:
                continue

            if self._cancel.cancelled:
                break

            self._total_turns += 1
            logger.info(f"brain turn #{self._total_turns}: \"{rtext.text[:40]}\"")
            self._sentence_id = 0

            try:
                def _on_sentence(sentence_text: str):
                    if self._cancel.cancelled:
                        return
                    s = Sentence(
                        text=sentence_text,
                        conversation_id=rtext.conversation_id,
                        sentence_id=self._sentence_id,
                        is_last=False,
                        interruptible=True,
                    )
                    self._sentence_id += 1
                    SentenceQueue.put(s)
                    logger.info(f"brain sentence #{s.sentence_id}: \"{sentence_text[:40]}\"")

                self._engine.stream_chat(rtext.text, on_sentence=_on_sentence)
            except Exception as e:
                logger.error(f"brain turn #{self._total_turns} failed: {e}")

            # 发送 is_last
            try:
                SentenceQueue.put(Sentence(
                    text="",
                    conversation_id=rtext.conversation_id,
                    sentence_id=self._sentence_id,
                    is_last=True,
                    interruptible=False,
                ))
            except q.Full:
                pass

        logger.info(f"brain worker stopped (turns: {self._total_turns})")

    def stop(self):
        self._cancel.cancel()
        if self._thread:
            self._thread.join(timeout=3.0)
        logger.info(f"brain worker stopped (turns: {self._total_turns})")
