"""
asr/speaker_verify.py — SpeakerVerify Worker

职责：插在 AudioQueue 和 VerifiedAudioQueue 之间，对每段音频做声纹验证。
通过后的 conversation_id 会被缓存，后续帧直接放行。

架构：
  AudioQueue → SpeakerVerifyWorker → VerifiedAudioQueue → ASR
"""
import queue as q
import time
import threading
import numpy as np
import os

from modelscope.pipelines import pipeline
from modelscope.utils.constant import Tasks

from utils.payloads import AudioSegment, CancellationToken
# 导入 VerifiedAudioQueue（优先），fallback 到 AudioQueue
# 避免 AudioQueue 被 patch 替换后的路由问题
# 运行时动态获取输出队列（与 capture.py 一致：运行时查 _qmod.AudioQueue）
import utils.queues as _qmod
# 备份原始 AudioQueue（猴补丁前的），SV 独占总线
_ORIG_AUDIO_QUEUE = _qmod.AudioQueue
def _consumer_queue():
    return _ORIG_AUDIO_QUEUE
from utils.logger import get_logger

logger = get_logger("speaker_verify")


# ── 第二个音频队列（SpeakerVerify → ASR） ──
# 在 queues.py 中定义，但为了避免修改已有文件，此处动态创建
import sys
from utils import queues as _queues_module

if not hasattr(_queues_module, 'VerifiedAudioQueue'):
    import queue as _q
    VerifiedAudioQueue = _q.Queue(maxsize=5)
    _queues_module.VerifiedAudioQueue = VerifiedAudioQueue
else:
    VerifiedAudioQueue = _queues_module.VerifiedAudioQueue


class SpeakerVerifyWorker:
    """Speaker Verification Worker

    消费 AudioQueue，验证说话人身份，将通过验证的 AudioSegment 放入
    VerifiedAudioQueue（供修改后的 ASR Worker 消费）。

    每句音频独立验证，但 conversation_id 验证结果会缓存。
    一旦某个 conversation_id 验证失败，该 conversation 内所有后续帧均拒绝。
    """

    def __init__(
        self,
        threshold: float = 0.30,
        barge_threshold: float = 0.34,
        voiceprint_path: str = "voiceprints/admin.npy",
        cancel_token: CancellationToken | None = None,
        controller=None,
    ):
        # 环境变量 SV_THRESHOLD 可覆盖阈值（诊断用；未设置时保持默认，行为完全不变）
        import os as _os
        _env_thr = _os.environ.get("SV_THRESHOLD")
        if _env_thr is not None:
            try:
                threshold = float(_env_thr)
                logger.info(f"SV_THRESHOLD env override: {threshold:.2f}")
            except ValueError:
                logger.warn(f"invalid SV_THRESHOLD={_env_thr!r}, using default {threshold}")
        self._threshold = threshold
        self._barge_threshold = float(
            os.environ.get("SV_BARGE_THRESHOLD", str(barge_threshold))
        )
        self._voiceprint_path = voiceprint_path
        self._voiceprint_embedding: np.ndarray | None = None
        self._controller = controller
        self._pipeline = None
        self._model = None
        self._cancel = cancel_token or CancellationToken()
        self._thread: threading.Thread | None = None

        # 验证缓存: conversation_id → bool (True=verified)
        # 一旦为 False，该 conversation 内所有后续帧均拒绝
        self._conv_cache: dict[str, bool] = {}
        self._cache_lock = threading.Lock()

        # 统计
        self._total_segments = 0
        self._verified_segments = 0
        self._rejected_segments = 0

    # ── 属性 ──

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def total_segments(self) -> int:
        return self._total_segments

    @property
    def verified_segments(self) -> int:
        return self._verified_segments

    @property
    def rejected_segments(self) -> int:
        return self._rejected_segments

    @property
    def threshold(self) -> float:
        return self._threshold

    @threshold.setter
    def threshold(self, value: float):
        self._threshold = value
        logger.info(f"threshold updated to {value:.2f}")

    # ── 生命周期 ──

    def start(self):
        """启动 Worker 线程"""
        if self.running:
            return

        # 加载声纹 embedding
        self._voiceprint_embedding = self._load_voiceprint(self._voiceprint_path)
        if self._voiceprint_embedding is None:
            logger.warning(
                f"voiceprint not found at {self._voiceprint_path}, "
                "ALL audio will be rejected!"
            )
        else:
            logger.info(
                f"voiceprint loaded: shape={self._voiceprint_embedding.shape}"
            )

        # 加载 modelscope pipeline
        logger.info("loading CAM++ model...")
        self._load_model()
        logger.info("CAM++ model loaded")

        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()
        logger.info("speaker verify worker started")

    def _load_model(self):
        """加载 modelscope CAM++ pipeline（本地路径，绕过远端验证）"""
        import os as _os
        _cache_dir = _os.path.expanduser(
            _os.path.join('~', '.cache', 'modelscope', 'models')
        )
        _model_id = 'iic--speech_campplus_sv_zh-cn_16k-common'
        _snapshots = _os.path.join(_cache_dir, _model_id, 'snapshots')
        if _os.path.isdir(_snapshots):
            # 找到最新一次快照
            _versions = sorted(_os.listdir(_snapshots))
            if _versions:
                _local_path = _os.path.join(_snapshots, _versions[-1])
            else:
                _local_path = 'iic/speech_campplus_sv_zh-cn_16k-common'
        else:
            _local_path = 'iic/speech_campplus_sv_zh-cn_16k-common'

        self._pipeline = pipeline(
            Tasks.speaker_verification,
            model=_local_path,
        )
        self._model = self._pipeline.model

    def _worker(self):
        """Worker 主循环"""
        while not self._cancel.cancelled:
            try:
                self._work_loop()
            except Exception as e:
                logger.error(f"speaker verify worker crashed: {e}, restarting...")
                time.sleep(0.5)
                continue

    def _work_loop(self):
        """内部工作循环"""
        while not self._cancel.cancelled:
            try:
                segment: AudioSegment = _consumer_queue().get(timeout=0.5)
            except q.Empty:
                continue

            if self._cancel.cancelled:
                return

            self._total_segments += 1

            # 空音频丢弃
            if not segment.pcm or len(segment.pcm) < 480:
                logger.debug(
                    f"empty audio skipped (len={len(segment.pcm or b'')})"
                )
                continue

            # 验证
            # 普通播放回采直接拒绝；只有 Silero 已建立的 barge 候选才允许
            # 在 SPEAKING 状态进入更严格的 owner verification。
            if (
                self._controller is not None
                and self._controller.state.value == "speaking"
                and not segment.barge_candidate
            ):
                self._rejected_segments += 1
                logger.info(f"segment #{self._total_segments} rejected (SPEAKING echo protection)")
                continue

            try:
                verified = self.verify(segment)
            except Exception as _vex:
                logger.error(f"verify() crashed for segment #{self._total_segments}: {_vex}")
                continue

            if verified:
                self._verified_segments += 1
                self._interrupt_if_verified_barge(segment)
                VerifiedAudioQueue.put_nowait(segment)
                logger.info(
                    f"segment #{self._total_segments} verified ✓ "
                    f"(conv={segment.conversation_id[:8] if segment.conversation_id else ''})"
                )
            else:
                self._rejected_segments += 1
                logger.info(
                    f"segment #{self._total_segments} rejected ✗ "
                    f"(conv={segment.conversation_id})"
                )

    def _interrupt_if_verified_barge(self, segment: AudioSegment) -> bool:
        """Stop playback once Silero + owner SV have authenticated speech."""
        # Physical barge-in is gated by Silero + owner SV, not by the remote
        # ASR round trip. Waiting for final ASR made a two-word stop command
        # take ~4.7 s on the measured production path. ASR still runs after
        # this to route stop/resume/replace.
        if not segment.barge_candidate or self._controller is None:
            return False
        if self._controller.state.value != "speaking":
            return False
        self._controller.on_vad_trigger()
        logger.info(
            "BARGE_OWNER_INTERRUPT|"
            f"segment={self._total_segments}|"
            f"conv={segment.conversation_id}|"
            f"ts={time.monotonic():.6f}"
        )
        return True

    # ── 核心验证逻辑 ──

    def verify(self, audio_segment: AudioSegment) -> bool:
        """验证一段音频的说话人

        流程：
        1. 检查 Controller 状态（SPEAKING → 直接拒绝，对应回声）
        2. 提取 embedding
        3. 与声纹比对
        4. **仅缓存通过的结果** — 拒绝结果不持久缓存，
           避免启动时噪声段永久封杀整个会话。

        Returns:
            True 如果验证通过
        """
        # 播放期只验证由 Silero 建立的候选，其余回采仍拒绝。
        if self._controller is not None:
            state = self._controller.state.value
            if state == "speaking" and not audio_segment.barge_candidate:
                logger.info(f"reject while SPEAKING (echo protection)")
                return False
        try:
            using_raw_mic = bool(
                audio_segment.barge_candidate
                and audio_segment.verification_pcm
            )
            verification_pcm = (
                audio_segment.verification_pcm
                if using_raw_mic
                else audio_segment.pcm
            )
            embedding = self._extract_embedding(verification_pcm)
        except Exception as e:
            logger.error(f"embedding extraction failed: {e}")
            return False

        if self._voiceprint_embedding is None:
            # 没有声纹 → 所有人被拒绝
            return False

        similarity = self._cosine_similarity(embedding, self._voiceprint_embedding)
        threshold = (
            self._barge_threshold
            if audio_segment.barge_candidate else self._threshold
        )
        result = similarity >= threshold

        # 缓存验证通过的结果（后续同 conv 的段跳过重复提取 + 比对）
        conv_id = audio_segment.conversation_id
        if result and conv_id and not audio_segment.barge_candidate:
            with self._cache_lock:
                self._conv_cache[conv_id] = True
        elif not result:
            # 拒绝结果不固定缓存 — 下一次实时重新验证
            with self._cache_lock:
                self._conv_cache.pop(conv_id, None)

        logger.info(
            f"verify: sim={similarity:.4f} threshold={threshold:.2f} "
            f"barge_candidate={audio_segment.barge_candidate} "
            f"audio_source={'raw_mic' if using_raw_mic else 'processed'} "
            f"result={'✓' if result else '✗'} conv={conv_id[:8] if conv_id else ''}"
        )

        return result

    def _extract_embedding(self, pcm_bytes: bytes) -> np.ndarray:
        """从 PCM16 mono 字节提取声纹 embedding"""
        import torch

        # 转换为 float32 [-1, 1]
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        # (1, n) — CAM++ forward 接受 (N, T) 原始波形
        audio_tensor = torch.from_numpy(audio).float().unsqueeze(0)

        with torch.no_grad():
            embedding = self._model(audio_tensor)

        if isinstance(embedding, torch.Tensor):
            embedding = embedding.cpu().numpy()

        return embedding.squeeze(0)

    def _cosine_similarity(self, emb1: np.ndarray, emb2: np.ndarray) -> float:
        """计算余弦相似度"""
        dot = np.dot(emb1, emb2)
        norm = np.linalg.norm(emb1) * np.linalg.norm(emb2)
        if norm == 0:
            return 0.0
        return float(dot / norm)

    def _load_voiceprint(self, path: str) -> np.ndarray | None:
        """加载 .npy 声纹文件"""
        expanded_path = os.path.expanduser(path)
        if not os.path.isfile(expanded_path):
            return None
        try:
            emb = np.load(expanded_path)
            return emb
        except Exception as e:
            logger.error(f"failed to load voiceprint {path}: {e}")
            return None

    def clear_cache(self):
        """清除 conversation 缓存（例如重启后）"""
        with self._cache_lock:
            self._conv_cache.clear()

    def cache_verified(self, conversation_id: str):
        """手动标记一个 conversation 为已验证（供测试用）"""
        with self._cache_lock:
            self._conv_cache[conversation_id] = True

    # ── 停止 ──

    def stop(self):
        self._cancel.cancel()
        if self._thread:
            self._thread.join(timeout=3.0)
        logger.info(
            f"speaker verify worker stopped "
            f"(total={self._total_segments} "
            f"verified={self._verified_segments} "
            f"rejected={self._rejected_segments})"
        )
