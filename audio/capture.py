"""
capture.py — §4/§5 Capture Pipeline（Milestone 3B：采集 + VAD 分段）

架构：
  Microphone → InputStream Callback → RawAudioQueue → Capture Worker → RingBuffer
                                                                        ↓
                                                                   VAD 状态机
                                                                        ↓
                                                                  AudioSegment
                                                                        ↓
                                                                  AudioQueue

设计约束（全部来自 RUNTIME_DESIGN.md）：
  - Callback 只做 put_nowait()（Invariant #5，禁止阻塞）
  - Queue 满时只统计 dropped_frames，永不阻塞
  - RingBuffer 只有一个 Writer（Capture Worker）
  - timestamp 使用 time.monotonic()（§24）
  - Frame 不可变
  - VAD 只有 SILENCE/VOICE 两个状态
  - VAD 不直接操作 ConversationController、ControlQueue、ASR
  - VAD 唯一输出：AudioSegment → AudioQueue
"""
import time
import os
import threading
import queue as q
from typing import Optional

import sounddevice as sd
import numpy as np

from dataclasses import dataclass

from audio.ringbuffer import RingBuffer
from utils.payloads import Frame, AudioSegment, RuntimeEvent, ControlMessage
from utils.queues import RawAudioQueue, AudioQueue as _ORIG_AUDIO_QUEUE
from audio.preprocessor import AudioPreprocessor
from audio.playback_buffer import PlaybackBuffer
from audio.speech_gate import SileroSpeechGate
from utils.logger import get_logger


logger = get_logger("capture")


def _pcm_sha1(pcm_bytes: bytes) -> str:
    """VOICE_BASELINE：计算 PCM 段的 sha1 前 8 位（供 VAD→ASR 核对串线）。"""
    import hashlib
    return hashlib.sha1(pcm_bytes).hexdigest()[:8]


def select_input_device(preferred_name: str = "UGREEN CM564", preferred_index: int = None) -> int:
    """自动选择输入设备。
    1. 如果指定了 preferred_index，直接返回
    2. 未指定 → 按设备名关键字匹配，返回查找到的第一个设备
    3. 匹配失败 → 返回系统默认输入设备
    打印选中的设备信息。
    """
    if preferred_index is not None:
        dev = sd.query_devices(preferred_index)
        logger.info(f"[INPUT DEVICE] 强制指定: index={preferred_index}, "
                    f"name=\"{dev['name']}\", "
                    f"hostapi={sd.query_hostapis()[dev['hostapi']]['name']}, "
                    f"samplerate={dev['default_samplerate']:.0f}")
        return preferred_index

    devices = sd.query_devices()
    candidates = []
    for i, d in enumerate(devices):
        if d['max_input_channels'] > 0 and preferred_name.lower() in d['name'].lower():
            candidates.append((i, d, sd.query_hostapis()[d['hostapi']]['name']))

    if not candidates:
        default = sd.default.device[0]
        dev = sd.query_devices(default)
        logger.warn(f"[INPUT DEVICE] 未找到匹配 \"{preferred_name}\"，回退默认: "
                    f"index={default}, name=\"{dev['name']}\"")
        return default

    # 按 HostAPI 优先级排序：MME > WASAPI > DirectSound > WDM-KS > 其他
    priority = {"MME": 0, "Windows WASAPI": 1, "Windows DirectSound": 2, "Windows WDM-KS": 3}
    candidates.sort(key=lambda c: priority.get(c[2], 99))

    idx, dev, api = candidates[0]
    logger.info(f"[INPUT DEVICE] 匹配到 \"{preferred_name}\": "
                f"index={idx}, name=\"{dev['name']}\", "
                f"hostapi={api}, samplerate={dev['default_samplerate']:.0f}")
    return idx

# 使用模块加载时缓存的原始 AudioQueue
_ORIG_OUTPUT_QUEUE = _ORIG_AUDIO_QUEUE
def _output_queue():
    return _ORIG_OUTPUT_QUEUE
from runtime.control_dispatcher import ControlListener

# 类型提示用字符串，避免循环导入
# from controller import ConversationController


# ── VAD 状态 ──

class VadState:
    SILENCE = "silence"
    VOICE = "voice"

# 打断检测：在 VAD MUTE 状态下，仅当能量超过此值时可能触发打断
# 需要高于 TTS 回声能量，用户正常说话通常能超过
INTERRUPT_ENERGY_THRESHOLD = 20.0
# 打断需累计足够多的 Silero 人声窗口，约 190ms，过滤门声/摩擦等非语音。
INTERRUPT_MIN_SPEECH_WINDOWS = 6


class Capture:
    """§4 Capture Pipeline（纯采集）

    RawAudioQueue 中的数据帧单位：16000Hz, 16bit, mono, 30ms 帧（480 采样点=960 字节）
    """

    FRAME_SIZE = 480       # 30ms @ 16000Hz
    SAMPLE_RATE = 16000
    DTYPE = "int16"
    CHANNELS = 1
    DEVICE = 1             # 默认值，实际在 __init__ 中按 config 自动选择

    # ── VAD 参数（int16 量纲 RMS：环境噪音 0.5-30，真人说话 285+，峰值 1000+）──
    # 由 GPT 建议 + 作者真实人声实测校准（_mic_hi.pcm：静音中位 5，语音中位 285-571）
    VAD_START_RMS = 200.0    # 进入 VOICE 状态阈值（连续 START_FRAMES 帧超过才触发）
    VAD_CONTINUE_RMS = 100.0 # VOICE 状态内维持阈值（低于此算静音帧）
    START_FRAMES = 3         # 连续 ≥START_RMS 的帧数，达到才 SILENCE→VOICE（90ms）
    END_SILENCE_MS = 600     # VOICE 内连续静音 ≥600ms 结束本轮（GPT 建议，勿降到500防切碎中文思考停顿）
    # 播放期候选只需给声纹验证一个完整短句；不应沿用普通
    # 对话的 600ms 思考停顿。Silero 已连续确认人声，240ms 尾静音
    # 可让“等一下”更快进入 owner SV，普通对话分段不受影响。
    BARGE_END_SILENCE_MS = 240
    PRE_ROLL_MS = 180        # 触发后向 RingBuffer 回补前导音量帧（防首字被切，=6 帧）
    MIN_SPEECH_MS = 250      # 低于此时长的段视为噪声/气息段，若整体低能量则丢弃
    MAX_SPEECH_MS = 8000     # 最长录音时长（仅兜底，不主动作为正常切段手段；原 10s 易把多次说话并段）
    MIN_SPEECH_RMS = 120.0   # 低于此段内峰值能量的短段直接丢弃（滤咳嗽/敲击等非语音）

    def __init__(self, ring: RingBuffer, metrics: Optional['MetricsCollector'] = None,
                 controller: Optional['ConversationController'] = None,
                 device_name: str = "UGREEN CM564", device_index: Optional[int] = None,
                 voice_baseline: bool = False,
                 echo_backend: Optional[object] = None,
                 playback_buffer: Optional[PlaybackBuffer] = None,
                 barge_in_enabled: bool = False,
                 turn_end_gate: Optional[object] = None):
        self._ring = ring
        self._metrics = metrics
        self._controller = controller
        self._voice_baseline = voice_baseline
        self._turn_end_gate = turn_end_gate
        self._running = False
        self._stream: Optional[sd.InputStream] = None
        self._thread: Optional[threading.Thread] = None
        self._dropped_count = 0
        self._callback_count = 0
        # 按名字自动选择设备，支持调试覆盖
        self._device = select_input_device(device_name, device_index)
        self._seq = 0  # Frame sequence counter

        # ── AEC 接线（真 WebRTC AEC；默认 None = 旧 Identity 透传 / mute 基线） ──
        self._echo_backend = echo_backend
        self._playback_buffer = playback_buffer
        self._aec_wired = (echo_backend is not None and playback_buffer is not None)
        # 默认关闭：只有 author 明确 JARVIS_AEC_OPEN_MIC=1 才在播放期间开放 VAD。
        # 这样旧的 mute 基线完全不变，AEC 失败也不误开放麦克风。
        self._aec_open_mic = (
            self._aec_wired
            and os.getenv("JARVIS_AEC_OPEN_MIC", "0") == "1"
        )
        _backend_name = (
            type(echo_backend).__name__
            if echo_backend is not None else "Identity/default"
        )
        if self._aec_open_mic and _backend_name == "IdentityBackend":
            raise RuntimeError(
                "JARVIS_AEC_OPEN_MIC=1 but backend is IdentityBackend")

        # ── Barge-in（打断）独立开关（GPT 2026-08-05）：
        #    默认关闭。只有真实 WebRTC AEC + open-mic 成功时才允许开启（fail-closed）。
        #    不隐式用 aec_open_mic 开启——打断开关 / 基线模式 / 开放麦克风三者解耦。 ──
        self._barge_in_enabled = bool(barge_in_enabled)
        self._barge_in_ready = (
            self._barge_in_enabled
            and self._aec_open_mic
            and self._aec_wired
            and _backend_name == "WebRTCBackend"
        )
        self._barge_speech_gate = (
            SileroSpeechGate(
                threshold=float(os.getenv("JARVIS_BARGE_SPEECH_THRESHOLD", "0.55"))
            )
            if self._barge_in_enabled else None
        )
        if self._barge_in_enabled and not self._barge_speech_gate.available:
            self._barge_in_ready = False
            logger.error(
                "BARGE_SPEECH_GATE_UNAVAILABLE|barge_in_disabled=True|error=%s",
                self._barge_speech_gate.error,
            )
            raise RuntimeError(
                "Barge-in requested but Silero speech gate failed to load: "
                f"{self._barge_speech_gate.error}"
            )
        elif self._barge_in_enabled:
            logger.info(
                "BARGE_SPEECH_GATE_READY|model=silero|threshold=%.2f",
                self._barge_speech_gate.threshold,
            )
        if self._barge_in_enabled and not self._barge_in_ready:
            raise RuntimeError(
                "Barge-in requested without production WebRTC AEC "
                "(need JARVIS_AEC_ENABLED=1 + JARVIS_AEC_OPEN_MIC=1 + WebRTCBackend)")
        logger.info(
            "BARGE_IN_CAPTURE|"
            f"enabled={self._barge_in_enabled}|"
            f"ready={self._barge_in_ready}|"
            f"backend={_backend_name}|"
            f"voice_baseline={self._voice_baseline}"
        )

        # ── 音频前处理管线（capture 唯一依赖；默认 Identity 透传；AEC 接线后真消回声） ──
        self._preprocessor = AudioPreprocessor(
            playback_buffer=playback_buffer,
            echo_backend=echo_backend,
        )
        logger.info(
            "AEC_CAPTURE_WIRING|"
            f"wired={self._aec_wired}|"
            f"backend={_backend_name}|"
            f"playback_buffer="
            f"{type(playback_buffer).__name__ if playback_buffer else 'None'}|"
            f"open_mic={self._aec_open_mic}"
        )

        # ── VAD 状态机 ──
        self._vad_state = VadState.SILENCE
        self._speech_frames: list[Frame] = []      # 当前语音段的帧
        self._last_voice_mono = 0.0                # 最近一帧语音的时间戳（END_SILENCE_MS 用）
        self._speech_counter = 0                   # 连续语音帧数
        self._segment_start_mono = 0.0             # 当前语音段起始时间
        self._last_commit_hash = ""               # 上一提交段的 sha1（Turn-级去重：同段只提交一次）
        self._last_commit_mono = 0.0              # 上一提交段的时间戳

        # ── 当前会话 ID（由 Controller 通过 set_conversation_id 设置） ──
        self._current_conversation_id = ""
        # ── 唤醒词状态（默认未唤醒，v1 不启用） ──
        self._wake_muted = False
        # ── VAD 统计累计（每帧） ──
        self._vad_inference_count = 0
        self._vad_inference_total_ms = 0.0
        # ── 打断检测状态 ──
        self._interrupt_energy_counter = 0
        self._interrupt_triggered = False
        # TTS 播放结束尾音抑制窗口（UNMUTE 后视同 muted 挡扬声器余音）
        self._post_unmute_guard_until = 0.0
        self._vad_muted = False

    # ── ControlListener 协议（RFC-001） ──

    def on_control_event(self, event, payload=None):
        """接收控制事件（RFC-001 ControlListener 协议）"""
        if event == RuntimeEvent.MUTE_VAD:
            self._mute_vad()
            logger.debug("capture received MUTE_VAD via Dispatcher")
        elif event == RuntimeEvent.UNMUTE_VAD:
            self._unmute_vad()
            logger.debug("capture received UNMUTE_VAD via Dispatcher")
        elif event == RuntimeEvent.RESET_VAD:
            self._reset_vad_state()
            logger.debug("capture received RESET_VAD via Dispatcher")
        elif event == RuntimeEvent.START_LISTEN:
            logger.debug("capture received START_LISTEN via Dispatcher")
        elif event == RuntimeEvent.SHUTDOWN:
            self._running = False
            logger.info("capture received SHUTDOWN via Dispatcher")
        elif event == RuntimeEvent.INTERRUPT:
            # 忽略 INTERRUPT — 由 RESET_VAD 处理 VAD 重置
            pass

    def set_conversation_id(self, conversation_id: str):
        """设置当前会话 ID。由 ConversationController 在 start_conversation 时调用。"""
        self._current_conversation_id = conversation_id

    @property
    def speech_active(self) -> bool:
        return self._vad_state == VadState.VOICE

    @property
    def dropped_frames(self) -> int:
        return self._dropped_count

    @property
    def callback_count(self) -> int:
        return self._callback_count

    @property
    def running(self) -> bool:
        return self._running

    # ── InputStream Callback（Invariant #5：绝不阻塞） ──

    def _audio_callback(self, indata: np.ndarray, frames: int,
                        _timestamp, status):
        """PortAudio Callback。只做 put_nowait()，永不阻塞。"""
        if status:
            print(f"[capture/audio_callback] status: {status}", flush=True)
        self._callback_count += 1
        try:
            RawAudioQueue.put_nowait(indata.copy())
        except q.Full:
            self._dropped_count += 1
            if self._dropped_count <= 5:
                print(f"[capture] RawAudioQueue full, dropped frame #{self._dropped_count}",
                      flush=True)
            elif self._dropped_count % 100 == 0:
                print(f"[capture] RawAudioQueue full, dropped "
                      f"{self._dropped_count} frames", flush=True)

    # ── VAD 工具 ──

    @staticmethod
    def _calc_rms(pcm_bytes: bytes) -> float:
        """计算 PCM16 mono 的 RMS 能量值"""
        arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float64)
        return float(np.sqrt(np.mean(arr ** 2)))

    def _flush_audio_segment(self):
        """将 _speech_frames 封装为 AudioSegment 送入 AudioQueue。
        含刀1（轮次切分）双保险：
          - MIN_SPEECH 过滤：短于 MIN_SPEECH_MS 且整体能量低于 MIN_SPEECH_RMS 的段丢弃（滤咳嗽/气息/敲击）
          - Turn-级去重：同段 sha1 在 1.5s 内重复到达只提交一次（防系统重复提交）
        """
        if not self._speech_frames:
            return
        frames = self._speech_frames
        start_ts = frames[0].timestamp
        end_ts = frames[-1].timestamp
        dur_ms = int((end_ts - start_ts) * 1000)
        pcm = b"".join(f.pcm for f in frames)
        raw_pcm = b"".join((f.raw_pcm or f.pcm) for f in frames)
        max_energy = max(f.energy for f in frames)

        # ── 刀1 过滤 A：最短时长 + 低能量 → 丢弃（非语音短突发）──
        if dur_ms < self.MIN_SPEECH_MS and max_energy < self.MIN_SPEECH_RMS:
            logger.debug(f"VAD: drop short low-energy seg dur={dur_ms}ms rms={round(max_energy,1)} "
                         f"(seq={frames[0].sequence}-{frames[-1].sequence})")
            self._speech_frames = []
            self._interrupt_energy_counter = 0
            self._interrupt_triggered = False
            return

        # ── 刀1 过滤 B：Turn-级去重（同 hash 1.5s 内重复只提交一次）──
        _sha = _pcm_sha1(pcm)
        now = time.monotonic()
        if self._last_commit_hash == _sha and (now - self._last_commit_mono) < 1.5:
            logger.debug(f"VAD: dedupe segment sha1={_sha} (repeat within 1.5s)")
            self._speech_frames = []
            self._interrupt_energy_counter = 0
            self._interrupt_triggered = False
            return

        # VAD 统计：段内最高能量归一化作为置信度
        confidence = min(max_energy / self.VAD_START_RMS, 1.0) if self.VAD_START_RMS > 0 else 0.0
        # 段内 VAD 推理平均耗时
        seg_inferences = len(frames)  # 每帧一次推理
        avg_duration_ms = self._vad_inference_total_ms / seg_inferences if seg_inferences else 0
        seg = AudioSegment(
            pcm=pcm,
            sample_rate=self.SAMPLE_RATE,
            start_time=start_ts,
            end_time=end_ts,
            conversation_id=self._current_conversation_id,
            vad_confidence=round(confidence, 4),
            vad_duration_ms=round(avg_duration_ms, 2),
            barge_candidate=self._interrupt_triggered,
            verification_pcm=(raw_pcm if self._interrupt_triggered else b""),
        )
        # INFERENCE_DONE: 上报给 MetricsCollector
        if self._metrics:
            self._metrics.record_vad_inference(
                confidence=confidence,
                duration_ms=avg_duration_ms,
            )
        try:
            _output_queue().put_nowait(seg)
        except q.Full:
            logger.warn(f"AudioQueue full, dropped {len(frames)} frames")
        # 记录最近提交（去重用）
        self._last_commit_hash = _sha
        self._last_commit_mono = now
        # VOICE_BASELINE 链路日志：VAD_SEGMENT（含 segment hash，供与 ASR_INPUT 核对）
        if self._voice_baseline:
            logger.info(f"[VAD_SEGMENT] id={seg.conversation_id[:8] if seg.conversation_id else '?'} "
                        f"seq={frames[0].sequence}-{frames[-1].sequence} "
                        f"nbytes={len(seg.pcm)} dur_ms={dur_ms} "
                        f"rms={round(max_energy,1)} sha1={_sha}")
        self._speech_frames = []
        self._interrupt_energy_counter = 0
        self._interrupt_triggered = False

    def _mute_vad(self):
        """静音 VAD：TTS 播放期间不输出 AudioSegment。
        GPT 复审：进入 mute 时清掉旧尾音窗口，不依赖旧计时器决定状态。
        """
        self._vad_muted = True
        self._post_unmute_guard_until = 0.0
        # 新一轮 TTS 开始，允许产生一次新的 barge-in（GPT 2026-08-05）
        self._interrupt_energy_counter = 0
        self._interrupt_triggered = False
        logger.debug("VAD muted (TTS playing)")

    def _can_barge_in(self) -> bool:
        """Barge-in 是否可用（GPT 2026-08-05）：
        独立 JARVIS_BARGE_IN_ENABLED + 真 WebRTC AEC + open-mic + SPEAKING 中。
        """
        return (
            self._barge_in_ready
            and self._controller is not None
            and self._controller.is_speaking
        )

    # TTS 播放结束后扬声器尾音抑制窗口（GPT 刀3：UNMUTE 后余音被 VAD 当人声
    # → seq=1009 紧跟 PLAYBACK_DONE 捡到 rms=241 尾音"羊。"触发新 turn）。
    # 用时间戳非阻塞，窗口内视同 muted（不 sleep、不清 VAD 状态）。
    # 实测校准：250ms 挡尾音，用户立刻开口丢首字风险由 START_FRAMES(~180ms) 补偿。
    UNMUTE_TAIL_GUARD_MS = 250

    def _unmute_vad(self):
        """恢复 VAD 输出，但进入尾音抑制窗口（窗口内视同 muted 挡扬声器余音）"""
        self._vad_muted = False
        self._post_unmute_guard_until = time.monotonic() + self.UNMUTE_TAIL_GUARD_MS / 1000.0
        logger.debug(
            f"VAD unmuted (tail-guard {self.UNMUTE_TAIL_GUARD_MS}ms active)")

    def _reset_vad_state(self):
        """重置 VAD 状态机。打断/会话结束/ASR 错误后调用。"""
        self._speech_frames.clear()
        if self._turn_end_gate is not None:self._turn_end_gate.reset()
        self._speech_counter = 0
        self._last_voice_mono = 0.0
        self._vad_state = VadState.SILENCE
        self._interrupt_energy_counter = 0
        self._interrupt_triggered = False
        logger.debug(f"VAD state reset (seq={self._seq})")

    def _is_vad_muted(self) -> bool:
        return getattr(self, '_vad_muted', False)
    def _wake_mute(self):
        """保留空方法，避免调用处报错"""
        pass

    def _wake_unmute(self):
        """保留空方法，避免调用处报错"""
        pass

    def _is_effectively_muted(self) -> bool:
        """TTS 播放时静音。检查 Controller 状态 + 本地 VAD MUTE 标记 + 尾音抑制窗口。"""
        # 如果 Controller 在 SPEAKING 状态，VAD 应该静音
        if self._controller and self._controller.is_speaking:
            return True
        if self._is_vad_muted():
            return True
        # UNMUTE 后尾音抑制窗口内视同 muted（挡扬声器余音被当人声）
        if time.monotonic() < getattr(self, '_post_unmute_guard_until', 0.0):
            return True
        return False

    # ── AEC 辅助（真 WebRTC AEC 接线，GPT 2026-08-05） ──

    @staticmethod
    def _as_i16_array(value) -> np.ndarray:
        """把 bytes/ndarray 统一成 int16, shape=(480,)。"""
        if isinstance(value, (bytes, bytearray, memoryview)):
            array = np.frombuffer(value, dtype="<i2")
        else:
            array = np.asarray(value, dtype=np.int16)
        array = array.reshape(-1)
        if array.size != 480:
            raise ValueError(
                f"Capture/AEC expected 480 samples, got {array.size}")
        return array

    @staticmethod
    def _rms_i16(value) -> float:
        array = Capture._as_i16_array(value).astype(np.float32)
        if array.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(array * array)))

    def _should_gate_vad_for_mute(self) -> bool:
        """保留旧 mute 基线；AEC 开放模式才绕过播放静音。"""
        return (
            self._is_effectively_muted()
            and not self._aec_open_mic
        )

    def _maybe_log_aec_frame(self, raw_mic, processed_mic) -> None:
        """每 100 帧记录一次 AEC 处理前后 RMS / reference 统计（诊断旁路，不改 DSP）。"""
        if not self._aec_wired:
            return
        if self._seq % 100 != 0:
            return
        before = self._rms_i16(raw_mic)
        after = self._rms_i16(processed_mic)
        if before > 0.0 and after > 0.0:
            attenuation_db = 20.0 * np.log10(
                max(after, 1e-6) / max(before, 1e-6))
        elif before > 0.0:
            attenuation_db = -120.0
        else:
            attenuation_db = 0.0
        pb_stats = (
            self._playback_buffer.stats()
            if self._playback_buffer is not None else {}
        )
        logger.info(
            "AEC_FRAME|"
            f"seq={self._seq}|"
            f"backend={type(self._echo_backend).__name__}|"
            f"open_mic={self._aec_open_mic}|"
            f"mic_rms_before={before:.2f}|"
            f"mic_rms_after={after:.2f}|"
            f"attenuation_db={attenuation_db:.2f}|"
            f"ref_rms={pb_stats.get('last_reference_rms', 0.0):.6f}|"
            f"ref_nonzero_frames="
            f"{pb_stats.get('nonzero_reference_frames', 0)}|"
            f"rendered_24k="
            f"{pb_stats.get('rendered_samples_24k', 0)}|"
            f"generated_16k="
            f"{pb_stats.get('generated_samples_16k', 0)}|"
            f"conservation_error="
            f"{pb_stats.get('conservation_error_samples', 0.0):.3f}"
        )

    # ── Capture Worker（唯一 RingBuffer Writer + VAD） ──

    def _rollback_frames(self, nframes: int) -> list:
        """从 RingBuffer 取最近 nframes 帧（PRE_ROLL），按 sequence 升序返回。
        用于触发时回补前导帧，避免首字（爆破音前导能量）被 VAD 切掉。
        """
        if nframes <= 0:
            return []
        n = len(self._ring)
        recent = self._ring.snapshot(max(0, n - nframes), None)
        try:
            recent.sort(key=lambda f: f.sequence)
        except Exception:
            pass
        return recent

    def _worker(self):
        """Capture Worker 主循环。
        从 RawAudioQueue 取帧 → 写入 RingBuffer → VAD 状态机 → AudioSegment → AudioQueue
        """
        logger.info("capture worker started")
        while self._running:
            try:
                indata = RawAudioQueue.get(timeout=0.1)
            except q.Empty:
                continue

            # 音频前处理（每帧必须执行，包括 TTS 播放 / tail guard 期间，
            # 否则 reference timeline 不被消费，解除 mute 后拿到陈旧 ref）。
            # 默认 Identity 透传；AEC 接线后 processed = AEC 处理后的 mic。
            processed_mic = self._preprocessor.process(indata)
            processed_mic = self._as_i16_array(processed_mic)
            self._maybe_log_aec_frame(indata, processed_mic)

            # 生成 Frame（§24：time.monotonic()）
            self._seq += 1
            # 后续所有 VAD / RMS / Frame 必须用 processed_mic（AEC 处理后），不直接看原始 indata
            pcm_bytes = processed_mic.astype("<i2", copy=False).tobytes()
            t_vad_start = time.perf_counter()
            energy = self._calc_rms(pcm_bytes)
            vad_duration_ms = (time.perf_counter() - t_vad_start) * 1000
            self._vad_inference_count += 1
            self._vad_inference_total_ms += vad_duration_ms
            frame = Frame(
                sequence=self._seq,
                timestamp=time.monotonic(),
                pcm=pcm_bytes,
                energy=energy,
                raw_pcm=self._as_i16_array(indata).astype(
                    "<i2", copy=False
                ).tobytes(),
            )
            self._ring.append(frame)

            # ── VAD 状态机（SILENCE / VOICE） ──
            # 进 VOICE 用高门槛 START_RMS（滤噪音）；VOICE 内维持用低门槛 CONTINUE_RMS（防轻声断句）
            is_voice = energy > self.VAD_CONTINUE_RMS
            is_loud = energy > self.VAD_START_RMS

            # 打断检测：Barge-in 可用时（真AEC+open-mic+SPEAKING）用独立阈值
            # 检测播放期人声候选。这里只标记并继续收音；真正打断必须等
            # SpeakerVerify + ASR 产出有效文本，避免把残余 TTS 回声当成用户。
            # 与正常 VAD 分段分离：普通 VAD 用高阈值，打断用 INTERRUPT_ENERGY_THRESHOLD。
            if self._can_barge_in():
                is_speech, speech_prob = self._barge_speech_gate.process(processed_mic)
                is_interrupt_voice = (
                    energy >= INTERRUPT_ENERGY_THRESHOLD and is_speech
                )
                if is_interrupt_voice:
                    self._interrupt_energy_counter += 1
                else:
                    # 必须是连续帧，不允许零碎噪声累积（GPT 修正：不递减）
                    self._interrupt_energy_counter = 0
                if (
                    self._interrupt_energy_counter >= INTERRUPT_MIN_SPEECH_WINDOWS
                    and not self._interrupt_triggered
                ):
                    self._interrupt_triggered = True
                    logger.info(
                        "BARGE_SPEECH_CANDIDATE_CONFIRMED|"
                        f"seq={self._seq}|"
                        f"energy={energy:.2f}|"
                        f"threshold={INTERRUPT_ENERGY_THRESHOLD}|"
                        f"speech_prob={speech_prob:.3f}|"
                        f"frames={self._interrupt_energy_counter}"
                    )
                elif not self._interrupt_triggered:
                    logger.debug(
                        "BARGE_CANDIDATE|"
                        f"seq={self._seq}|"
                        f"energy={energy:.2f}|"
                        f"speech_prob={speech_prob:.3f}|"
                        f"speech={is_speech}|"
                        f"count={self._interrupt_energy_counter}|"
                        f"threshold={INTERRUPT_ENERGY_THRESHOLD}"
                    )
            else:
                # Barge-in 不可用 → 重置打断状态
                self._interrupt_energy_counter = 0
                self._interrupt_triggered = False
                if self._barge_speech_gate is not None:
                    self._barge_speech_gate.reset()

            # Silero 已确认播放期人声时，即使声音较轻也启动正常 VAD 分段，
            # 让 SV/ASR 能拿到完整候选；这里只影响候选后的收段，不触发打断。
            if self._interrupt_triggered:
                is_loud = True

            # 任何原因导致的静音（TTS 播放期间 VAD 被静音）。
            # 默认旧基线：muted 时跳过 VAD（升音门静音）。
            # AEC 开放模式（JARVIS_AEC_OPEN_MIC=1）：不静音，VAD 直接看 AEC 处理后的 mic。
            if self._should_gate_vad_for_mute():
                continue

            # ── VAD 状态机主循环 ──
            if self._vad_state == VadState.SILENCE:
                if is_loud:
                    self._speech_counter += 1
                    if self._speech_counter >= self.START_FRAMES:
                        # SILENCE → VOICE：连续 START_RMS 帧达到门槛
                        # 回补前导帧（PRE_ROLL），避免首字被切
                        pre = self._rollback_frames(max(1, int(self.PRE_ROLL_MS / 30)))
                        have = {sf.sequence for sf in self._speech_frames}
                        for pf in pre:
                            if pf.sequence not in have:
                                self._speech_frames.append(pf)
                                have.add(pf.sequence)
                        if frame.sequence not in have:
                            self._speech_frames.append(frame)
                        self._speech_frames.sort(key=lambda f: f.sequence)
                        self._vad_state = VadState.VOICE
                        self._last_voice_mono = frame.timestamp
                        self._segment_start_mono = frame.timestamp
                        logger.debug(f"VAD: SILENCE→VOICE (seq={frame.sequence}, pre={len(pre)})")
                else:
                    # SILENCE 下非高能帧：重置语音计数
                    self._speech_counter = 0
                    continue
            else:
                # VOICE 状态
                if is_voice:
                    # 持续语音（≥CONTINUE_RMS）：更新最后语音时间戳
                    self._last_voice_mono = frame.timestamp
                # 收集语音帧（去重，防止与 pre-roll 重复）
                if not any(sf.sequence == frame.sequence for sf in self._speech_frames):
                    self._speech_frames.append(frame)

                # ── 刀1 核心：停顿 END_SILENCE_MS 结束本轮 ──
                # 用时间戳判断（比帧计数稳，帧可能被 AudioQueue drop 导致计数漂移）
                # 多次说话（你好→停顿→你好）在此处被切成独立轮次，不再并成 8s 大段
                end_silence_ms = (
                    self.BARGE_END_SILENCE_MS
                    if self._interrupt_triggered
                    else self.END_SILENCE_MS
                )
                if self._turn_end_gate is not None:
                    end_silence_ms = self._turn_end_gate.minimum_silence_ms
                # The upper provider only polls Queue/Event, without waiting for
                # ML. If it holds this pause, the original safety cut still runs.
                if ((frame.timestamp - self._last_voice_mono) >= end_silence_ms / 1000
                        and (self._turn_end_gate is None or self._turn_end_gate.should_end(
                            self._speech_frames,self._last_voice_mono,frame.timestamp))):
                    self._flush_audio_segment()
                    self._vad_state = VadState.SILENCE
                    self._speech_counter = 0
                    logger.debug(
                        "VAD: VOICE→SILENCE "
                        f"(end-silence {end_silence_ms}ms at seq={frame.sequence})"
                    )
                    continue

                # 强制截断（MAX_SPEECH_MS）：仅兑底防无限录音，不作为正常切段手段
                if (frame.timestamp - self._segment_start_mono) >= self.MAX_SPEECH_MS / 1000:
                    self._flush_audio_segment()
                    self._vad_state = VadState.SILENCE
                    self._speech_counter = 0
                    logger.debug(f"VAD: force cut at {self.MAX_SPEECH_MS}ms (seq={frame.sequence})")

        # 退出时如果有残留段，刷新
        self._flush_audio_segment()
        logger.info("capture worker stopped")

    # ── 生命周期 ──

    def start(self, device: Optional[int] = None):
        """启动采集。创建 InputStream + Worker 线程。"""
        if self._running:
            return
        self._running = True

        if device is not None:
            self._device = device

        self._stream = sd.InputStream(
            callback=self._audio_callback,
            samplerate=self.SAMPLE_RATE,
            channels=self.CHANNELS,
            dtype=self.DTYPE,
            device=self._device,
            blocksize=self.FRAME_SIZE,
        )
        self._stream.start()
        logger.info(f"input stream started (device={self._device})")

        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        logger.info(f"capture worker thread started")

    def stop(self):
        """停止采集。关闭 Stream + Worker。"""
        self._running = False

        if self._thread:
            self._thread.join(timeout=2.0)

        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

        logger.info(f"capture stopped (ring buffer: {len(self._ring)} frames, "
                    f"dropped: {self._dropped_count})")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.stop()
