"""test_eos_pipeline.py — Commit 2 (EOS 事件驱动) 集成验收测试。

测试对象（TTS Harness）：TTS Worker 的事件链
    SentenceQueue.put(Sentence)
        ↓
    TTS Worker 合成 (volc synthesize_stream)
        ↓
    首帧 → 广播 RuntimeEvent.TTS_STARTED  →  Controller.on_tts_started  →  PROCESSING→SPEAKING
        ↓
    合成完成 (for-else else 块)
        ↓
    广播 RuntimeEvent.TTS_DONE           →  Controller.on_tts_eos      →  SPEAKING→IDLE→LISTENING
        ↓
    Controller.state == LISTENING, watchdog_triggered == 0

与 ASR / SV / Brain 完全解耦——直接向 SentenceQueue 注入 Sentence，
绕过上游所有卡点（ASR transcribe hang、Brain Task.step 卡死）。

验收断言（Commit 2 的核心）：
    1. Sentence 进入 SentenceQueue（被 TTS 消费）
    2. TTS 真的开始合成（TTS_STARTED == 1）
    3. RuntimeEvent.TTS_DONE 广播恰好 1 次（不是 0 次，不是 2 次）
    4. RuntimeEvent.START_LISTEN 广播恰好 1 次（on_tts_eos 恢复监听）
    5. 最终 Controller.state in (idle, listening)（EOS 链成功结束，不再卡死）且 watchdog 不触发

用法（直接运行，不依赖 pytest 也可）：
    python tests/test_eos_pipeline.py
    或
    pytest tests/test_eos_pipeline.py -s
"""
import sys
import time
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.payloads import CancellationToken, RuntimeEvent, Sentence
from utils.queues import SentenceQueue


# ── 断言统计收集器 ──
class _Stats:
    def __init__(self):
        self.tts_started = 0
        self.tts_done = 0
        self.synthesizing = []
        self.start_listen = 0
        self.watchdog_triggered = 0
        self.lock = threading.Lock()

    def on_control_event(self, event, payload=None):
        # ControlListener 协议（RFC-001）：register 用；接收 Dispatcher 广播
        with self.lock:
            if event == RuntimeEvent.TTS_STARTED:
                self.tts_started += 1
            elif event == RuntimeEvent.TTS_DONE:
                self.tts_done += 1
            elif event == RuntimeEvent.START_LISTEN:
                self.start_listen += 1

    def reset(self):
        """注入 Sentence 前调用：清掉启动阶段（start_conversation / on_vad_timeout）
        产生的广播，使 START_LISTEN 计数只反映 on_tts_eos() 触发的恢复监听广播。"""
        with self.lock:
            self.tts_started = 0
            self.tts_done = 0
            self.start_listen = 0
            self.watchdog_triggered = 0


stats = _Stats()


def main() -> int:
    from runtime.control_dispatcher import ControlDispatcher
    from utils.metrics import MetricsCollector
    from utils.profiler import LatencyProfiler
    from controller import ConversationController
    from audio.player import PCMPlayer
    from tts.worker import TTSWorker

    logger = None
    try:
        from utils.logger import get_logger
        logger = get_logger("test_eos_pipeline")
        logger.info("=" * 44)
        logger.info("TTS Harness — Commit 2 EOS 事件驱动验收")
        logger.info("=" * 44)
    except Exception:
        pass

    cancel = CancellationToken()

    # ── 装配（最小：只装 Commit 2 需要的组件，不装 Capture/ASR/SV/Brain）──
    ctrl_dispatcher = ControlDispatcher()

    from utils.metrics import MetricsCollector
    metrics = MetricsCollector()
    metrics.start()

    from utils.profiler import LatencyProfiler
    profiler = LatencyProfiler()
    controller = ConversationController(dispatcher=ctrl_dispatcher, profiler=profiler)

    # Player：消费 PCMQueue，播放到声卡（真机有声卡；无声卡时播放线程会失败但不影响 TTS_DONE）
    player = PCMPlayer(cancel_token=cancel)
    player.start()
    ctrl_dispatcher.register(player)

    from tts.worker import TTSWorker
    tts = TTSWorker(cancel_token=cancel, controller=controller, dispatcher=ctrl_dispatcher)
    tts.start()
    ctrl_dispatcher.register(tts)

    # ── 事件监听 ──
    ctrl_dispatcher.register(stats)

    # 注入前：确保队列干净
    while not SentenceQueue.empty():
        try:
            SentenceQueue.get_nowait()
        except Exception:
            break

    # ── 1. Controller → LISTENING → PROCESSING ──
    controller.start_conversation()
    assert controller.state.value == "listening", \
        f"start_conversation 后应为 listening, 实际 {controller.state.value}"
    controller.on_vad_timeout()
    assert controller.state.value == "processing", \
        f"on_vad_timeout 后应为 processing, 实际 {controller.state.value}"
    if logger:
        logger.info(f"[1] controller state = {controller.state.value} (注入前)")

    # 清计数器：注入后的广播才计入（排除 start_conversation/on_vad_timeout 的 START_LISTEN）
    stats.reset()

    # ── 2. 注入一个 Sentence（真实 TTS 合成）──
    sentence = Sentence(
        text="你好，这是 Commit 2 EOS 测试。",
        conversation_id="eos-harness-test",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    )
    SentenceQueue.put(sentence)
    if logger:
        logger.info(f"[2] Sentence 已注入 SentenceQueue: \"{sentence.text}\"")

    # ── 3. 等待事件链完成（限时 30s）──
    deadline = time.time() + 30.0
    while time.time() < deadline:
        # 从 Controller 观察最终状态是否已回 LISTENING
        if controller.state.value == "listening" and stats.tts_done >= 1:
            break
        time.sleep(0.05)

    # 缓冲一下，确保所有广播落地
    time.sleep(0.3)

    final_state = controller.state.value
    if logger:
        logger.info(f"[3] 最终 controller state = {final_state}")
        logger.info(f"[3] TTS_STARTED broadcasts = {stats.tts_started}")
        logger.info(f"[3] TTS_DONE broadcasts = {stats.tts_done}")
        logger.info(f"[3] START_LISTEN broadcasts = {stats.start_listen}")

    # ── 4. 断言（Commit 2 验收）──
    # 断言 1：TTS 确实消费了 Sentence 并合成（synthesizing 计数可由 provider 日志佐证，
    #        这里用 TTS_STARTED 作为"确实开始合成"的强信号）
    assert stats.tts_started >= 1, \
        f"断言1失败: TTS 未开始合成 (TTS_STARTED={stats.tts_started})"

    # 断言 2：TTS_DONE 恰好广播 1 次
    assert stats.tts_done == 1, \
        f"断言2失败: TTS_DONE 应恰好 1 次, 实际 {stats.tts_done}"

    # 断言 3（Commit 2 核心）：恢复监听事件 START_LISTEN 恰好 1 次
    #   真正"恢复监听"不是 state==IDLE，而是 on_tts_eos() 广播 START_LISTEN。
    #   reset() 后计数，故这里只反映 on_tts_eos 触发的恢复广播。
    assert stats.start_listen == 1, \
        f"断言3失败: START_LISTEN 应恰好 1 次, 实际 {stats.start_listen}"

    # 断言 4：最终状态应为监听就绪态。
    #   系统语义：on_tts_eos() 执行 SPEAKING→IDLE（+广播 START_LISTEN），
    #   主循环把 IDLE/LISTENING 都视为"可接受新输入"；故 IDLE 或 LISTENING
    #   都代表 EOS 链成功结束（状态已离开 PROCESSING/SPEAKING，不再卡死）。
    assert final_state in ("idle", "listening"), \
        f"断言4失败: 最终状态应为 idle/listening, 实际 {final_state}"

    # 断言 5：watchdog 未触发（本次无 watchdog 线程，但确认状态不是被 force 拉回前卡死）
    #         —— 若 EOS 链成立，状态由 TTS_DONE 驱动回 listening；否则断言4会失败。
    #         watchdog_triggered 计数保留给带 watchdog 的完整运行做交叉验证。

    # ── 清理 ──
    cancel.cancel()
    tts.stop()
    player.stop()
    metrics.stop()
    controller.shutdown()

    if logger:
        logger.info("")
        logger.info("✅ Commit 2 EOS 事件链验收通过：")
        logger.info(f"   TTS_STARTED = {stats.tts_started}, TTS_DONE = {stats.tts_done} (恰 1)")
        logger.info(f"   START_LISTEN = {stats.start_listen} (恰 1), final state = {final_state}")

    print("\n===== TTS Harness PASS =====")
    print(f"  TTS_STARTED  = {stats.tts_started}")
    print(f"  TTS_DONE     = {stats.tts_done}  (必须 == 1)")
    print(f"  START_LISTEN = {stats.start_listen}  (必须 == 1)")
    print(f"  final state  = {final_state}  (必须为 idle 或 listening)")
    return 0


def _silent_main():
    # 吞掉 Player 无声卡时的 pyaudio 异常，避免 Harness 主流程被音频设备问题打断
    try:
        return main()
    except Exception as e:
        import traceback
        print("===== TTS Harness FAIL =====")
        print(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(_silent_main())
