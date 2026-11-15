"""
metrics.py — Metrics Worker（RC1 新增）

唯一职责：统计 Runtime 运行时数据。
通过 ControlQueue 或 EventQueue 收集事件，定期输出报告。

度量项：
  - 对话数 / 打断数
  - ASR 到 Brain 首 Token 延迟
  - Brain 首 Sentence 到 TTS First PCM 延迟
  - PCM Queue 最大深度 / 丢弃
  - 线程数 / 内存使用
"""
import time
import threading
import queue as q
from dataclasses import dataclass, field
from typing import Optional

from utils.payloads import RuntimeEvent
from utils.queues import ControlQueue
from utils.logger import get_logger

logger = get_logger("metrics")


@dataclass
class MetricsSnapshot:
    conversations: int = 0
    interrupts: int = 0
    sentences_sent: int = 0
    pcm_chunks_played: int = 0
    pcm_bytes_played: int = 0
    asr_segments: int = 0
    brain_turns: int = 0
    tts_sentences: int = 0
    dropped_frames_capture: int = 0
    vad_segments: int = 0  # VAD 检测到的语音段数
    vad_total_duration_ms: float = 0.0  # VAD 推理总耗时（ms）
    vad_max_confidence: float = 0.0  # 本次报告周期内最高置信度


class MetricsCollector:
    """收集并定期打印 Runtime 统计"""

    def __init__(self, interval: float = 30.0):
        self._interval = interval
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self.snapshot = MetricsSnapshot()
        # 健康检查：可注册的线程参考
        self._health_checks: dict[str, threading.Thread] = {}

    def register_thread(self, name: str, thread: threading.Thread):
        """注册一个 Worker 线程，_report 时自动检查存活状态。"""
        self._health_checks[name] = thread

    def record_vad_inference(self, *, confidence: float, duration_ms: float):
        """记录一次 VAD 推理结果。由 Capture 在 flush_audio_segment 时调用。"""
        s = self.snapshot
        s.vad_segments += 1
        s.vad_total_duration_ms += duration_ms
        if confidence > s.vad_max_confidence:
            s.vad_max_confidence = confidence

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        logger.info("metrics collector started")

    def _worker(self):
        while self._running:
            time.sleep(self._interval)
            self._report()

    def _report(self):
        s = self.snapshot
        logger.info("=" * 40)
        logger.info("Runtime Metrics + Health")
        logger.info("-" * 20)
        logger.info("  Metric")
        logger.info(f"    Conversations: {s.conversations}")
        logger.info(f"    Interrupts:    {s.interrupts}")
        logger.info(f"    ASR segments:  {s.asr_segments}")
        logger.info(f"    Brain turns:   {s.brain_turns}")
        logger.info(f"    TTS sentences: {s.tts_sentences}")
        logger.info(f"    PCM chunks:    {s.pcm_chunks_played}")
        logger.info(f"    PCM bytes:     {s.pcm_bytes_played // 1024} KB")
        logger.info(f"    Dropped frames:{s.dropped_frames_capture}")
        logger.info(f"    VAD segments:  {s.vad_segments}")
        avg_ms = s.vad_total_duration_ms / s.vad_segments if s.vad_segments else 0
        logger.info(f"    VAD avg infer: {avg_ms:.1f}ms")
        logger.info(f"    VAD max conf:  {s.vad_max_confidence:.3f}")
        logger.info("  Health")
        # Queue 深度 — 全名打印，便于扩展
        from utils.queues import RawAudioQueue, AudioQueue, VerifiedAudioQueue, TextQueue, SentenceQueue, PCMQueue, ControlQueue
        q_depths = {
            "RawAudioQueue": RawAudioQueue.qsize(),
            "AudioQueue": AudioQueue.qsize(),
            "VerifiedAudioQueue": VerifiedAudioQueue.qsize(),
            "TextQueue": TextQueue.qsize(),
            "SentenceQueue": SentenceQueue.qsize(),
            "PCMQueue": PCMQueue.qsize(),
            "ControlQueue": ControlQueue.qsize(),
        }
        max_name = max(len(k) for k in q_depths)
        for name, size in q_depths.items():
            logger.info(f"    {name:<{max_name}} = {size}")
        logger.info("    注：sizes > 0 需排查，除非对应 Worker 正在消费中")
        # 线程存活状态
        alive = []
        dead = []
        for name, t in self._health_checks.items():
            (alive if t and t.is_alive() else dead).append(name)
        logger.info(f"    Threads: {threading.active_count()} total")
        if alive:
            logger.info(f"    Registered alive: {', '.join(alive)}")
        if dead:
            logger.warn(f"    DEAD: {', '.join(dead)}")
        logger.info("=" * 40)
        # 不重置，累加直到进程退出

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
        logger.info("metrics collector stopped")
