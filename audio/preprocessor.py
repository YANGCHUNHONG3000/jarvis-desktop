"""
preprocessor.py — AudioPreprocessor（音频前处理管线入口）

架构边界：
  Capture (16k mic frame)
        │
        ▼
  AudioPreprocessor.process(frame)
        │
        ├── ReferenceSource      (queue consumer)
        ├── ReferenceAdapter     (24k→16k float32)
        ├── ReferenceStream      (chunk→30ms frame 的 FIFO sample buffer)
        └── EchoProcessor        (Backend Host；默认 IdentityBackend)
        │
        ▼
  processed 16k
        │
        ▼
  RMS → VAD → Sentence

职责链（每层只做一件事，互不知晓上下游细节）：
  PlaybackReferenceQueue
        │
  ReferenceSource      : "有没有新 chunk"（poll_latest）→ PCMChunk
        │
  ReferenceAdapter     : 24k int16 → 16k float32 → ndarray
        │
  ReferenceStream      : append(np.ndarray) / next_frame() → 480-sample | None
        │                  （只消费 samples，完全不知道 queue/PCMChunk/24k/16k）
  EchoProcessor        : process(mic_480, ref_480|None) → processed_480（Backend Host；默认 IdentityBackend）
        │
  AudioPreprocessor    : 编排以上，向 capture 暴露 process(frame)

这是 DSP Pipeline（内部实现），不是 Provider Pipeline（可换供应商）。
因此绝不引入 Selection / Factory / Registry —— AudioPreprocessor 是固定管线。
"""
from typing import Optional

import time
import numpy as np

from utils.payloads import PCMChunk


class ReferenceSource:
    """播放参考信号的 queue consumer。

    唯一职责：把队列里已积压的数据全部吸干，只保留最新的一块。

        Queue → poll_latest() → latest PCMChunk | None

    语义是 "poll latest"，不是 "get the reference to use"——后者是后续
    ReferenceAdapter 的职责。本类只做 queue consumer。
    """

    def __init__(self, queue):
        self._queue = queue
        self._latest_chunk: Optional[PCMChunk] = None

    def poll_latest(self) -> Optional[PCMChunk]:
        """同步吸干队列，返回最新一块（无新数据时返回上一次保留的）。

        复杂度几十微秒级（get_nowait），不阻塞调用方。
        """
        from queue import Empty
        while True:
            try:
                self._latest_chunk = self._queue.get_nowait()
            except Empty:
                break
        return self._latest_chunk


class ReferenceAdapter:
    """把播放器参考输出转成 DSP 域 16k float32 信号。

    契约（写死，保证纯粹格式转换器）：
        adapt(chunk: PCMChunk) -> np.ndarray
          - 输入：24 kHz、16-bit、mono PCM（PCMChunk.data bytes）
          - 输出：16 kHz、float32、单声道、shape=(N,)、归一化到 [-1, 1]

    降采样：24000 → 16000 = 2:3 整数比，scipy.signal.resample_poly（自带抗混叠）。
    不负责缓存、同步、时间戳、回声消除。
    """

    INPUT_SR = 24000
    OUTPUT_SR = 16000

    def adapt(self, chunk: PCMChunk) -> np.ndarray:
        """24k int16 bytes → 16k float32 ndarray（[-1,1]，单声道，shape=(N,)）。"""
        from scipy.signal import resample_poly

        x = np.frombuffer(chunk.data, dtype=np.int16).astype(np.float32) / 32768.0
        y = resample_poly(x, up=2, down=3).astype(np.float32)
        return np.clip(y, -1.0, 1.0)


class ReferenceStream:
    """把连续参考样本流切成固定 30ms（480 样本 @16k）的 frame。

    模型：连续 PCM 流（不是"一个个 chunk"）。变长块 append 进来，
    按 480 样本连续 next_frame() 切出。

    只负责：
        append(samples: np.ndarray)          — 尾部追加
        next_frame() -> Optional[np.ndarray] — 头部消费 480 样本

    完全不知道 queue / PCMChunk / 24k / 16k —— 只消费 float32 samples。
    以后 reference 来源换成 WASAPI loopback 也不用改这里。

    语义（streaming 契约）：
      - 连续调用不丢样本、不重复样本。
      - 只有当缓冲耗尽 且 未来无新样本可 append 时，next_frame() 才返回 None
        （由编排层决定"何时算真正 absent"——本类只负责样本层）。
    """

    FRAME_SIZE = 480  # 30ms @ 16000

    def __init__(self, frame_delay: int = 0, observer=None):
        """
        frame_delay: 参考帧延迟（30ms/frame，@16k 480 样本）。C1.2b ① 固定补偿。

        语义：reference 在 Render 时刻入队，但回声要经设备+声学路径后才到 mic
        （测量 ~291ms ≈ 10 帧）。要让 AEC 把 ref 帧 N 与 mic 帧 N+k 配对，
        需把 ref 延迟 k 帧再暴露。这是**测量驱动的固定对齐**（Integration），
        非 Adaptive / Tuning。frame_delay 必须来自测量（AlignmentReport），
        不允许魔法数字（作者红线）。

        observer: 可选观测回调（C1.2b Exp4，默认 None 行为零变化）。
        每次 next_frame() 调用时以 (calls, frames_appended, idx, ref_was_none)
        调用，用于诊断 ref 供给 vs capture 消费是否失配。**只观察不改行为。**
        """
        self._frame_delay = int(frame_delay)
        self._observer = observer
        # 单一 FIFO sample buffer（append 尾 / consume 头）；环形语义不在此引入。
        self._buffer = np.empty(0, dtype=np.float32)
        # 统计：累计 append/consume 样本数，供样本守恒验证
        self._total_appended = 0
        self._total_consumed = 0
        # 已 append 的帧数（供延迟语义：只发索引 < appended-frame_delay 的帧）
        self._frames_appended = 0
        # next_frame 调用计数（供延迟语义：ref 帧 idx = calls - frame_delay）
        self._calls = 0
        # streaming 状态：记录最近一次已 append 的 chunk 身份（对象身份去重）。
        # 归属本类 —— ReferenceSource 只负责 poll_latest()，
        # 而“这个 chunk 我 append 过没有”是 stream 自己的消费进度。
        self._last_seen_chunk: Optional[object] = None

    def feed(self, chunk: object, samples: np.ndarray) -> None:
        """按 chunk 身份去重后追加样本。

        只有新 chunk（对象身份不同）才 append；重复提供同一个 chunk
        （例如 poll_latest 缓存了上一次的 latest）会被忽略。

        这只是消费进度去重，不改变“只处理 float32 samples”的职责 ——
        chunk 仅作为身份标记传入，本类不解析 PCMChunk 内部结构。
        """
        if chunk is None or chunk is self._last_seen_chunk:
            return
        self._last_seen_chunk = chunk
        self.append(samples)

    def append(self, samples: np.ndarray) -> None:
        """尾部追加一段 16k float32 样本。"""
        if samples.size == 0:
            return
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        whole = (arr.size // self.FRAME_SIZE) * self.FRAME_SIZE
        self._buffer = np.concatenate([self._buffer, arr])
        self._total_appended += arr.size
        # 累计**总共** append 过的整数帧数（单调增，不随 buffer 消耗减少）
        self._frames_appended = self._total_appended // self.FRAME_SIZE

    def next_frame(self) -> Optional[np.ndarray]:
        """从头部消费一帧 480 样本；缓冲不足时返回 None（不截断残留）。

        frame_delay > 0（C1.2b ①）时：ref 帧 idx 只在被推迟 frame_delay 帧后
        才暴露——本次调用(第 self._calls 次)返回 ref 帧 (calls - frame_delay)，
        因此前 frame_delay 次调用返回 None，之后 ref 帧 0,1,2... 顺序出现。
        这使 ref 帧 N 与 mic 帧 N+frame_delay 配对（对齐声学回声：echo 滞后于
        render 的帧数）。frame_delay 必须来自测量（作者红线：非魔法数字）。
        """
        call = self._calls
        self._calls += 1
        idx = call - self._frame_delay                # 本次应发的 ref 帧序号
        if idx < 0 or idx >= self._frames_appended:
            if self._observer is not None:
                self._observer(call, self._frames_appended, idx, True)
            return None                               # 尚未到该帧 or 越界
        if self._buffer.size < self.FRAME_SIZE:
            if self._observer is not None:
                self._observer(call, self._frames_appended, idx, True)
            return None                               # 缓冲不足一整帧
        if self._observer is not None:
            self._observer(call, self._frames_appended, idx, False)
        frame = self._buffer[:self.FRAME_SIZE]
        self._buffer = self._buffer[self.FRAME_SIZE:]
        self._total_consumed += self.FRAME_SIZE
        return frame

    # ── 统计访问器（用于 streaming 验证：样本守恒） ──
    @property
    def buffered(self) -> int:
        return self._buffer.size

    @property
    def total_appended(self) -> int:
        return self._total_appended

    @property
    def total_consumed(self) -> int:
        return self._total_consumed


class EchoProcessor:
    """frame 处理契约：process(mic_480, reference_480|None) -> processed_480。

    Step A：升级为可插拔 Backend Host —— 委托给注入的 EchoBackend（默认
    IdentityBackend，bit-identical，行为零变化）。本类自身不再写死 identity，
    也不含 DSP；具体算法在 audio/echo/* 的 Backend 实现里。

    保留本类名与 process() 签名（向后兼容），内部转发给 audio.echo.EchoProcessor。
    """

    def __init__(self, backend: Optional["object"] = None):
        from audio.echo.processor import EchoProcessor as _Host
        self._host = _Host(backend=backend)

    def process(self, mic: np.ndarray, reference: Optional[np.ndarray] = None) -> np.ndarray:
        return self._host.process(mic, reference)


class AudioPreprocessor:
    """音频前处理管线编排层。

    Step 0   ：把前处理边界接到 capture（no-op）。               ✅ 完成
    Step 1B  ：持有 ReferenceSource。                           ✅ 完成
    Step 2   ：持有 ReferenceAdapter（24k→16k）。               ✅ 完成
    Step 3   ：接入 ReferenceStream + EchoProcessor，process()
               真正拉取 reference 走整条链，但 EchoProcessor 仍 identity，
               输出与输入一致（行为零变化）。                    ✅ 完成
    Step 3.5 ：可选的旁路观测回调 on_frame(mic, ref, ts)，Recorder 用它同步
               录制 reference + mic。回调默认 None，无回调时行为零变化
               （旁路录制，不影响 process 返回语义）。            ✅ 完成
    Step A    ：EchoProcessor 升级为可插拔 Backend Host（audio/echo/*）。
               默认注入 IdentityBackend（bit-identical，行为零变化）；
               可注入 TestBackend（半音量）等验证调用链。          ← 本次
    """

    def __init__(self, reference_source: Optional[ReferenceSource] = None,
                 reference_adapter: Optional[ReferenceAdapter] = None,
                 echo_backend: Optional[object] = None,
                 on_frame=None,
                 reference_delay_frames: int = 0,
                 stream_observer=None,
                 playback_buffer: Optional[object] = None,
                 aec_input_observer=None):
        self._reference_source = reference_source
        self._reference_adapter = reference_adapter or ReferenceAdapter()
        # C1.2b ①：reference_delay_frames>0 时，ReferenceStream 持有 delay 帧，
        # 使 ref 帧 N 与 mic 帧 N+k 配对（对齐声学回声，测量驱动，非魔法数字）。
        # C1.2b Exp4：stream_observer 透传给 ReferenceStream（只观察 ref 供给节奏，默认 None）。
        self._reference_stream = ReferenceStream(frame_delay=reference_delay_frames,
                                                  observer=stream_observer)
        # C1.2b：playback_buffer（PlaybackBuffer）作为连续 render timeline reference 源。
        # 提供时，process() 直接从 buffer.pull_reference_frame() 拿连续 16k float32 ref
        # （绕过 chunk 边界 ReferenceStream，消除 starvation）。默认 None = 旧行为不变。
        # 由明确 owner（AudioRuntime/调用方）注入同一实例，非 singleton。
        self._playback_buffer = playback_buffer
        # C1.2b 诊断：累计 ref 能量（供"aec_receive_far_energy > 0"验收，GPT Commit 2）。
        self._ref_energy_sum = 0.0
        self._ref_energy_frames = 0
        self._ref_consumed_count = 0
        # RI-002 Exp1：记录上一帧实际送入 EchoProcessor 的 ref（供 window profile）。
        # 只读诊断，不改 DSP 行为。
        self._last_reference = None
        # Step A：EchoProcessor 是可插拔 Backend Host。echo_backend=None 时
        # 注入默认 IdentityBackend（行为零变化，与 Step 3 完全一致）。
        self._echo_processor = EchoProcessor(backend=echo_backend)
        # 可选的旁路观测回调 on_frame(mic, ref, ts)。
        # 默认 None：不回调，process 行为与之前完全一致（旁路 + 向后兼容）。
        self._on_frame = on_frame
        # RI-002 Exp4-RI：AEC 输入边界 observer（validation instrumentation）。
        # 紧贴 EchoProcessor 输入，记录"AEC 实际吃进去的 far"(ref_hash/energy)
        # + near/proc energy。默认 None = 行为零变化。不改 ReferenceStream /
        # PlaybackBuffer / AEC / VAD —— 只给 AEC 输入增加观察能力。
        # 签名: aec_input_observer(frame_id, ref, near, proc, ts)
        self._aec_input_observer = aec_input_observer
        self._aec_frame_id = 0

    # ── C1.2b 诊断访问器（Commit 2 验收：reference 不再为空 / far energy > 0） ──

    @property
    def reference_consumed_frames(self) -> int:
        """送入 EchoProcessor 的非 None reference 帧数。应 > 0。"""
        return int(self._ref_consumed_count)

    @property
    def last_reference(self):
        """RI-002 Exp1：上一帧实际送入 EchoProcessor 的 reference（float32|None）。"""
        return self._last_reference

    @property
    def last_speech_probability(self):
        """RI-002 Exp7：上一帧 AEC Backend 的 speech_probability（DTD/near-activity 代理）。
        只读观测；Backend 无此属性时返回 None。不改 DSP。
        经兼容封装 _host 转发到 audio.echo.EchoProcessor.backend。"""
        try:
            ep = self._echo_processor
            host = getattr(ep, "_host", ep)   # 兼容封装吃透：_host 或直接 backend
            be = host.backend
            return getattr(be, "last_speech_probability", None)
        except Exception:
            return None

    @property
    def aec_frame_id(self) -> int:
        """RI-002 Exp4-RI：已处理的 AEC 输入帧数（observer 计数）。"""
        return int(self._aec_frame_id)

    @property
    def reference_energy(self) -> float:
        """已送入 reference 的平均 RMS 能量（aec_receive_far_energy）。应 > 0。"""
        if self._ref_energy_frames == 0:
            return 0.0
        return float(self._ref_energy_sum / self._ref_energy_frames)

    def process(self, frame: object) -> object:
        """处理一帧麦克风数据（16k, 480 int16 样本）。

        Step 3：把 reference 真正接进处理链——
          poll_latest → 若有新 chunk 则 adapt 后 append 进 stream → next_frame 取 480
          → EchoProcessor.process(mic, ref)（Host 委托；默认 IdentityBackend 返回 mic）。

        因此输出与输入严格一致（行为零变化），但 streaming contract 已建立。
        """
        # 拉取最新参考 chunk，降采样后喂给 ReferenceStream（内部按 chunk 身份去重）。
        # 用 feed() 而不是无条件 append：poll_latest 在无新 chunk 时会返回
        # 上一次缓存的 latest，若每次 process() 都 append 会让同一块被无限重复。
        # 去重状态属于 ReferenceStream（stream 消费进度），不属于 ReferenceSource。
        ref = None
        if self._playback_buffer is not None:
            # C1.2b：连续 render timeline reference 源（PlaybackBuffer）。
            # 直接取 16k float32 帧。None = 真实“尚未进入 speaker timeline”，
            # 不是错误/补零/阻塞（GPT 约束：capture 实时线程绝不 wait_for_frame）。
            ref = self._playback_buffer.pull_reference_frame()
        elif self._reference_source is not None:
            chunk = self._reference_source.poll_latest()
            if chunk is not None:
                self._reference_stream.feed(chunk, self._reference_adapter.adapt(chunk))
            # 取当前与 mic 帧对齐的 reference（可能 None：真 absent）
            ref = self._reference_stream.next_frame()

        # 旁路观测回调（Recorder 用）：把 (mic, ref, monotonic_ts) 暴露给外部录制。
        # 仅当 on_frame 被设置时才会调用；ref 为 None 表示该帧真无参考。
        # 同一 ts 下 mic 与 ref 帧严格配对 —— 共享同一时间基准。
        # 这不会改变 process 返回语义 —— 旁路录制，不参与 DSP。
        if self._on_frame is not None:
            self._on_frame(frame, ref, time.monotonic())

        # EchoProcessor 是 Backend Host：委托给注入的 Backend（默认 IdentityBackend 返回 mic）
        out = self._echo_processor.process(frame, ref)
        # RI-002 Exp4-RI：AEC 输入边界 observer（diagnostic only）。
        # 紧贴 EchoProcessor.process(mic, ref) 之后，记录 AEC 实际消费的 far
        # (hash/energy) + near/proc energy。旁路观察，不改 process 返回语义。
        if self._aec_input_observer is not None:
            self._aec_input_observer(self._aec_frame_id, ref, frame, out, time.monotonic())
            self._aec_frame_id += 1
        # RI-002 Exp1：记录本帧实际用的 ref（float32 480 或 None），供窗口画像。
        self._last_reference = ref
        # C1.2b 诊断：记录实际送入 EchoProcessor 的 ref 能量（far energy）。
        # ref 非 None 且非零时计入。用于验收“生产链 reference 不再为空 / far 不再是 0”。
        if ref is not None:
            self._ref_consumed_count += 1
            arr = np.asarray(ref, dtype=np.float64)
            if arr.size:
                self._ref_energy_sum += float(np.sqrt(np.mean(arr ** 2)))
                self._ref_energy_frames += 1
        return out
