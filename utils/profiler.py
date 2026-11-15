"""
profiler.py — Latency Profiler（RC1 新增）

追踪从麦克风到喇叭每一步的耗时。
使用 time.monotonic() 打时间戳，输出到控制台和统计文件。

链路：
  Mic → ASR → Brain First Token → Sentence → TTS First PCM → Speaker
"""
import time
import threading
import os
from dataclasses import dataclass, field
from typing import Optional

from utils.logger import get_logger

logger = get_logger("profiler")

PROFILER_OUT = os.environ.get("JARVIS_PROFILER_OUT",
                              os.path.join(os.path.dirname(__file__),
                                           "..", "logs", "latency.csv"))


@dataclass
class LatencyRecord:
    conversation_id: str = ""
    mic_start: float = 0.0       # VAD 开始录音
    vad_end: float = 0.0         # VAD 结束段
    asr_start: float = 0.0
    asr_end: float = 0.0         # ASR 识别完成
    brain_first_token: float = 0.0  # Brain 首个 delta 回调
    sentence_queued: float = 0.0    # 第一个 Sentence 入队
    tts_first_pcm: float = 0.0     # TTS Provider 产出第一个 PCMChunk
    pcm_queued: float = 0.0        # PCMChunk 入队时间
    player_callback: float = 0.0   # Player callback 消费（第一个 audible 样本）

    def record(self, field: str):
        """记录指定字段的当前时间戳"""
        setattr(self, field, time.monotonic())

    @property
    def mic_to_asr_ms(self) -> Optional[float]:
        if self.mic_start and self.asr_end:
            return (self.asr_end - self.mic_start) * 1000
        return None

    @property
    def asr_to_first_token_ms(self) -> Optional[float]:
        if self.asr_end and self.brain_first_token:
            return (self.brain_first_token - self.asr_end) * 1000
        return None

    @property
    def token_to_tts_first_pcm_ms(self) -> Optional[float]:
        if self.brain_first_token and self.tts_first_pcm:
            return (self.tts_first_pcm - self.brain_first_token) * 1000
        return None

    @property
    def total_ms(self) -> Optional[float]:
        if self.mic_start and self.player_callback:
            return (self.player_callback - self.mic_start) * 1000
        return None

    def report_line(self) -> str:
        parts = [
            self.conversation_id,
            _ms(self.mic_to_asr_ms),
            _ms(self.asr_to_first_token_ms),
            _ms(self.token_to_tts_first_pcm_ms),
            _ms(self.total_ms),
        ]
        return ",".join(parts)

    def report(self):
        logger.info(f"[Profiler:{self.conversation_id}]")
        logger.info(f"  Mic→ASR:           {_ms(self.mic_to_asr_ms)}")
        logger.info(f"  ASR→First Token:   {_ms(self.asr_to_first_token_ms)}")
        logger.info(f"  Token→First PCM:   {_ms(self.token_to_tts_first_pcm_ms)}")
        logger.info(f"  Total (Mic→Speaker): {_ms(self.total_ms)}")


def _ms(val: Optional[float]) -> str:
    if val is None:
        return "-"
    return f"{val:.0f}ms"


class LatencyProfiler:
    """延迟分析器 — 每个 Conversation 记录一条延迟链"""

    def __init__(self):
        self._current: Optional[LatencyRecord] = None
        self._records: list[LatencyRecord] = []
        self._lock = threading.Lock()
        self._out_path = PROFILER_OUT
        self._ensure_dir()

    def _ensure_dir(self):
        d = os.path.dirname(self._out_path)
        if d:
            os.makedirs(d, exist_ok=True)

    def start_conversation(self, conversation_id: str):
        with self._lock:
            self._current = LatencyRecord(conversation_id=conversation_id)

    def record(self, field: str):
        with self._lock:
            if self._current:
                self._current.record(field)

    def end_conversation(self):
        with self._lock:
            if self._current:
                self._current.report()
                self._records.append(self._current)
                self._write_csv(self._current)
                self._current = None

    def _write_csv(self, record: LatencyRecord):
        try:
            header = not os.path.exists(self._out_path)
            with open(self._out_path, "a", encoding="utf-8") as f:
                if header:
                    f.write("conversation_id,mic_to_asr,asr_to_first_token,"
                            "token_to_first_pcm,total_ms\n")
                f.write(record.report_line() + "\n")
        except Exception:
            pass

    @property
    def avg_total_ms(self) -> Optional[float]:
        totals = []
        for r in self._records:
            t = r.total_ms
            if t is not None:
                totals.append(t)
        if totals:
            return sum(totals) / len(totals)
        return None

    def summary(self):
        avg = self.avg_total_ms
        if avg is not None:
            logger.info(f"[Profiler] Avg total ({len(self._records)} convs): {avg:.0f}ms")
        logger.info(f"  Latency CSV: {self._out_path}")
