"""
payloads.py — §7 所有 Queue Payload 类型定义 + §22 CancellationToken
"""
from dataclasses import dataclass, field
from enum import Enum
import threading
import time


# ── §22 CancellationToken ──

class CancellationToken:
    """统一取消令牌。所有 Worker 每轮循环检查此标志。"""
    def __init__(self):
        self._cancelled = False
        self._lock = threading.Lock()

    def cancel(self):
        with self._lock:
            self._cancelled = True

    def reset(self):
        with self._lock:
            self._cancelled = False

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled


# ── §7.2 AudioQueue ──

@dataclass
class AudioSegment:
    """VAD 截取后送入 ASR 的音频段"""
    pcm: bytes              # 裸 PCM16 mono（little-endian）
    sample_rate: int        # 采样率（16000）
    start_time: float       # time.monotonic()
    end_time: float         # time.monotonic()
    conversation_id: str = ""  # 会话 ID，由 VAD/Controller 填充
    vad_confidence: float = 0.0   # VAD 推理置信度（归一化能量，0-1）
    vad_duration_ms: float = 0.0  # VAD 推理耗时（毫秒）
    barge_candidate: bool = False  # 播放期人声候选；owner SV 通过即物理打断
    # 播放期双路音频：pcm 是 AEC 后的 VAD/ASR 源；verification_pcm
    # 是同一时间窗的原始 mic，避免 AEC 非线性失真污染声纹 embedding。
    verification_pcm: bytes = b""


# ── §7.3 TextQueue ──

@dataclass
class RecognizedText:
    """ASR 识别结果（继承 AudioSegment 上下文）"""
    text: str               # 识别文本
    timestamp: float        # 使用 AudioSegment.end_time
    conversation_id: str = ""  # 会话 ID，继承自 AudioSegment
    confidence: float | None = None  # 置信度（SenseVoice 无置信度）
    barge_candidate: bool = False  # 来自已物理打断的播放期候选，供后续意图路由


# ── §7.4 SentenceQueue ──

@dataclass
class Sentence:
    """LLM 产出的一句待合成文本"""
    text: str               # 待合成句子
    conversation_id: str    # 会话 ID
    sentence_id: int        # 句中序号（0-based）
    is_last: bool           # 是否为最后一句
    interruptible: bool = True  # 此句是否可被打断（工具调用/关键信息设为 False）


# ── §7.5 PCMQueue（§28 修改版） ──

@dataclass
class PCMChunk:
    """TTS 产出的一帧 PCM 音频块"""
    data: bytes             # PCM 音频块（24kHz 16bit mono）
    conversation_id: str    # 会话 ID
    sentence_id: int        # 句中序号
    chunk_index: int        # 块序号（0-based）
    is_last: bool = False   # 本句的最后一块


# ── §7.6 ControlQueue 新增：InterruptCommand ──

@dataclass
class InterruptCommand:
    """Interrupt 携带的原因和目标会话"""
    conversation_id: str    # 要打断的会话 ID
    reason: str = "vad_trigger"  # 原因：vad_trigger / manual / timeout


# ── §9 Event Definitions ──

class RuntimeEvent(Enum):
    """§9 / §30 Event = Command, not State"""
    START_LISTEN     = "start_listen"
    STOP_LISTEN      = "stop_listen"
    START_PROCESS    = "start_process"
    START_TTS        = "start_tts"
    STOP_TTS         = "stop_tts"
    INTERRUPT        = "interrupt"
    FLUSH_PCM        = "flush_pcm"
    ECHO_CLEAN       = "echo_clean"
    RECONNECT_TTS    = "reconnect_tts"
    MUTE_VAD         = "mute_vad"
    UNMUTE_VAD       = "unmute_vad"
    RESET_VAD        = "reset_vad"  # 重置 VAD 状态机（RFC-001）
    TTS_STARTED      = "tts_started"  # TTS 第一帧 PCM 已产出
    TTS_DONE         = "tts_done"     # TTS 合成完成（最后一个 chunk 已产出，无后续）— 正常 EOS
    TTS_FAILED       = "tts_failed"   # TTS 合成失败（首帧未产出或中途连接中断/异常）— 非正常终止
    PLAYBACK_DONE    = "playback_done"  # 扬声器播完最后一块音频（仅 VOICE_BASELINE 启用；区别于 TTS_DONE=合成完, 播完才算数）
    WAKE             = "wake"
    SLEEP            = "sleep"
    SET_CONVERSATION = "set_conversation"
    SHUTDOWN         = "shutdown"


# ── §9 / §8 / §10 ControlMessage（带 payload） ──

@dataclass
class ControlMessage:
    """ControlQueue 的统一消息格式。不支持 event 直接裸放 Enum。"""
    event: RuntimeEvent
    payload: dict = field(default_factory=dict)


# ── TTS 失败语义：一句话恰好结束于 TTS_DONE 或 TTS_FAILED 二选一 ──

class TTSProviderError(Exception):
    """TTS Provider 层错误（连接中断 / 服务端拒绝 / 其它 provider 异常）。"""
    def __init__(self, message: str, *, reason: str = "provider"):
        super().__init__(message)
        self.reason = reason


class TTSTimeoutError(TTSProviderError):
    """TTS 首帧未在超时内产出（或整句未产出任何 PCM）→ 视为失败。"""
    def __init__(self, message: str):
        super().__init__(message, reason="timeout")


# ── §12 Frame（RingBuffer 基本单元） ──

_frame_counter = 0

@dataclass
class Frame:
    """RingBuffer 存储的基本单元（§12）"""
    pcm: bytes              # 音频帧
    timestamp: float        # time.monotonic()
    energy: float = 0.0     # RMS 能量值
    sequence: int = 0       # 全局递增帧序号，用于 Echo/Debug
    raw_pcm: bytes = b""    # 同帧原始 mic；仅播放期 SV 使用

    def __post_init__(self):
        if self.sequence == 0:
            global _frame_counter
            _frame_counter += 1
            object.__setattr__(self, 'sequence', _frame_counter)
