"""test_first_pcm_timeout.py — 健壮性：TTS 首帧超时（整句无 PCM）→ 恢复不会卡死。

测试目标（RFC-002 第一优先：健壮性）：
    一个 Sentence 若"从未产出任何 PCM"（FIRST_CHUNK_TIMEOUT / 无首帧），
    必须被判定为 **失败**（TTS_FAILED），而不是被当作"正常完成"。

    旧行为（bug）：synthesize_stream 在 FIRST_CHUNK_TIMEOUT 时默默 break 正常结束
       → worker 走 for-else 广播 TTS_DONE
       → 但 TTS_STARTED 从未广播（没首帧）→ controller 卡在 PROCESSING → 系统饿死

    新行为：整句无 PCM → synthesize_stream 抛 TTSTimeoutError
       → worker 捕获 → 广播 TTS_FAILED(reason="timeout")
       → controller.on_tts_failed → 从 PROCESSING 恢复 → IDLE → LISTENING → 可继续

验收断言（状态机不变量）：
    1. 每个 Sentence 恰好结束一次：TTS_DONE + TTS_FAILED == 1
    2. TTS_FAILED 广播恰好 1 次（reason=timeout）
    3. controller 从 PROCESSING 恢复到可监听状态 (idle/listening)
    4. 下一句还能正常合成（系统未饿死）

用假 provider（不连火山）快速、可复现、专注状态机。

用法：
    python tests/test_first_pcm_timeout.py
"""
import sys
import time
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.payloads import CancellationToken, RuntimeEvent, Sentence, TTSTimeoutError


# ── 假 provider：永远不产出任何 PCM，直接抛 TTSTimeoutError（模拟首帧超时）──
class _NoFirstChunkProvider:
    def synthesize_stream(self, sentence):
        # 立即抛超时——模拟"等待首帧超时/整句无 PCM"，等价真机 FIRST_CHUNK_TIMEOUT
        yield from _raise_timeout(sentence)


def _raise_timeout(sentence):
    raise TTSTimeoutError(
        f"simulated: no first PCM for #{sentence.sentence_id} (text={sentence.text!r})"
    )
    yield  # pragma: no cover


# ── 断言统计收集器 ──
class _Stats:
    def __init__(self):
        self.tts_started = 0
        self.tts_done = 0
        self.tts_failed = 0
        self.fail_reasons = []
        self.start_listen = 0
        self.lock = threading.Lock()

    def on_control_event(self, event, payload=None):
        with self.lock:
            if event == RuntimeEvent.TTS_STARTED:
                self.tts_started += 1
            elif event == RuntimeEvent.TTS_DONE:
                self.tts_done += 1
            elif event == RuntimeEvent.TTS_FAILED:
                self.tts_failed += 1
                self.fail_reasons.append((payload or {}).get("reason"))
            elif event == RuntimeEvent.START_LISTEN:
                self.start_listen += 1


def main() -> int:
    from runtime.control_dispatcher import ControlDispatcher
    from controller import ConversationController
    from utils.queues import SentenceQueue

    cancel = CancellationToken()
    ctrl_dispatcher = ControlDispatcher()
    controller = ConversationController(dispatcher=ctrl_dispatcher)
    ctrl_dispatcher.register(controller)

    from tts.worker import TTSWorker
    tts = TTSWorker(provider=_NoFirstChunkProvider(),
                    cancel_token=cancel, controller=controller,
                    dispatcher=ctrl_dispatcher)
    tts.start()
    ctrl_dispatcher.register(tts)

    stats = _Stats()
    ctrl_dispatcher.register(stats)

    # 队列干净
    while not SentenceQueue.empty():
        try:
            SentenceQueue.get_nowait()
        except Exception:
            break

    # ── 1. 进入 PROCESSING（首帧未出的前提状态）──
    controller.start_conversation()
    controller.on_vad_timeout()
    assert controller.state.value == "processing", controller.state.value

    # ── 2. 注入一个句（假 provider 立即失败）──
    SentenceQueue.put(Sentence(
        text="无首帧测试",
        conversation_id="timeout-test-1",
        sentence_id=0,
        is_last=True,
        interruptible=True,
    ))

    deadline = time.time() + 20.0
    while time.time() < deadline:
        if controller.state.value in ("idle", "listening") and stats.tts_failed >= 1:
            break
        time.sleep(0.05)
    time.sleep(0.3)

    final_state = controller.state.value
    print(f"[first_pcm_timeout] state={final_state} "
          f"started={stats.tts_started} done={stats.tts_done} "
          f"failed={stats.tts_failed} reasons={stats.fail_reasons} "
          f"start_listen={stats.start_listen}")

    # ── 3. 断言 ──
    assert stats.tts_failed == 1, \
        f"断言1失败: TTS_FAILED 应恰好 1 次, 实际 {stats.tts_failed}"
    assert stats.tts_done == 0, \
        f"断言2失败: 首帧失败时不应广播 TTS_DONE, 实际 {stats.tts_done}"
    assert stats.tts_done + stats.tts_failed == 1, \
        f"断言3失败(不变量): 每句应恰好结束一次 (DONE+FAILED==1), 实际 {stats.tts_done}+{stats.tts_failed}"
    assert stats.fail_reasons == ["timeout"], \
        f"断言4失败: reason 应为 ['timeout'], 实际 {stats.fail_reasons}"
    assert stats.tts_started == 0, \
        f"断言5失败: 首帧未产出不应 TTS_STARTED, 实际 {stats.tts_started}"
    assert final_state in ("idle", "listening"), \
        f"断言6失败: 应从 PROCESSING 恢复, 实际 {final_state}"

    # ── 4. 下一句还能说（未饿死）──
    # 用第二个假 provider 模式？这里验证状态机已可用：再触发一次失败路径，
    # 若能再收到 TTS_FAILED 并再次恢复，说明状态机没有卡死。
    stats2_started, stats2_failed, stats2_done = _run_second_sentence(tts, controller)
    assert stats2_failed == 1, f"断言7失败: 第二句应还能失败并恢复, 实际 failed={stats2_failed}"

    cancel.cancel()
    tts.stop()
    controller.shutdown()

    print("\n===== FIRST_PCM_TIMEOUT PASS =====")
    print(f"  TTS_FAILED = {stats.tts_failed} (恰 1, reason=timeout)")
    print(f"  TTS_DONE   = {stats.tts_done} (必须 0)")
    print(f"  DONE+FAILED= {stats.tts_done + stats.tts_failed} (不变量 =1)")
    print(f"  final state= {final_state} (已恢复监听)")
    return 0


def _run_second_sentence(tts, controller):
    """验证系统未饿死：注入第二句，应能再次失败并恢复。"""
    from utils.queues import SentenceQueue
    from runtime.control_dispatcher import ControlDispatcher
    stats = _Stats()
    # 复用 controller 的 dispatcher 注册临时监听
    dispatcher = controller._dispatcher
    dispatcher.register(stats)
    SentenceQueue.put(Sentence(
        text="第二句",
        conversation_id="timeout-test-2",
        sentence_id=1,
        is_last=True,
        interruptible=True,
    ))
    deadline = time.time() + 20.0
    while time.time() < deadline:
        if stats.tts_failed >= 1 and controller.state.value in ("idle", "listening"):
            break
        time.sleep(0.05)
    time.sleep(0.3)
    dispatcher.unregister(stats)
    return stats.tts_started, stats.tts_failed, stats.tts_done


if __name__ == "__main__":
    import traceback
    try:
        sys.exit(main())
    except Exception:
        print("===== FIRST_PCM_TIMEOUT FAIL =====")
        print(traceback.format_exc())
        sys.exit(1)
