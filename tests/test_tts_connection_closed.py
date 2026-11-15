"""test_tts_connection_closed.py — 健壮性：TTS 中途 ConnectionClosed → 恢复不会卡死。

测试目标（RFC-002 第一优先：健壮性）：
    一个 Sentence 在**已产出首帧**（已进入 SPEAKING）后，连接中途被中止
    （ConnectionClosed / 10053 的 Python 侧表现），必须被判定为 **失败**
    （TTS_FAILED, reason="connection_closed"），而不是静默饿死 / 误当成功。

旧行为（bug 链）：
    synthesize_stream 生成器正常 break（甚至 FIRST_CHUNK_TIMEOUT）→ worker for-else
    广播 TTS_DONE → 但 controller 一直在 SPEAKING，TTS_DONE 正常恢复 → 这其实不卡死。
    真正的旧 bug 是"首帧未出时"（见 test_first_pcm_timeout）。本测试聚焦"中途断"：
    已进 SPEAKING 后 ConnectionClosed，必须走 TTS_FAILED 而非 TTS_DONE 或静默。

新行为：
    provider 在 yield 首帧后抛 websockets ConnectionClosed
      → worker 捕获 → 广播 TTS_FAILED(reason="connection_closed")
      → controller.on_tts_failed → SPEAKING→IDLE→LISTENING → 可继续

验收断言（状态机不变量）：
    1. 每个 Sentence 恰好结束一次：TTS_DONE + TTS_FAILED == 1
    2. TTS_FAILED 广播恰好 1 次（reason=connection_closed）
    3. TTS_STARTED 广播 1 次（首帧确实产出，进入 SPEAKING）
    4. controller 从 SPEAKING 恢复到可监听状态 (idle/listening)
    5. 下一句还能正常合成（系统未饿死）

用假 provider（不连火山）快速、可复现、专注状态机。

用法：
    python tests/test_tts_connection_closed.py
"""
import sys
import time
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils.payloads import CancellationToken, RuntimeEvent, Sentence, PCMChunk
import websockets


# ── 假 provider：yield 首帧后抛 ConnectionClosed（模拟 10053 的 Python 侧）──
class _MidStreamCloseProvider:
    def synthesize_stream(self, sentence):
        yield PCMChunk(
            data=b"FAKE-PCM-HEADER",
            conversation_id=sentence.conversation_id,
            sentence_id=sentence.sentence_id,
            chunk_index=0,
            is_last=False,
        )
        # 第二次迭代：抛连接被中止
        raise websockets.exceptions.ConnectionClosed(
            rcvd=None, sent=None, rcvd_then_sent=None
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
    tts = TTSWorker(provider=_MidStreamCloseProvider(),
                    cancel_token=cancel, controller=controller,
                    dispatcher=ctrl_dispatcher)
    tts.start()
    ctrl_dispatcher.register(tts)

    stats = _Stats()
    ctrl_dispatcher.register(stats)

    while not SentenceQueue.empty():
        try:
            SentenceQueue.get_nowait()
        except Exception:
            break

    # ── 1. 进入 PROCESSING → 注入句 → 首帧触发 SPEAKING → 中途断 ──
    controller.start_conversation()
    controller.on_vad_timeout()
    assert controller.state.value == "processing", controller.state.value

    SentenceQueue.put(Sentence(
        text="中途断连测试",
        conversation_id="conn-closed-test-1",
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
    print(f"[conn_closed] state={final_state} "
          f"started={stats.tts_started} done={stats.tts_done} "
          f"failed={stats.tts_failed} reasons={stats.fail_reasons} "
          f"start_listen={stats.start_listen}")

    # ── 2. 断言 ──
    assert stats.tts_failed == 1, \
        f"断言1失败: TTS_FAILED 应恰 1 次, 实际 {stats.tts_failed}"
    assert stats.tts_done == 0, \
        f"断言2失败: 中途断不应广播 TTS_DONE, 实际 {stats.tts_done}"
    assert stats.tts_done + stats.tts_failed == 1, \
        f"断言3失败(不变量): 每句应恰好结束一次, 实际 {stats.tts_done}+{stats.tts_failed}"
    assert stats.fail_reasons == ["connection_closed"], \
        f"断言4失败: reason 应为 ['connection_closed'], 实际 {stats.fail_reasons}"
    assert stats.tts_started == 1, \
        f"断言5失败: 首帧应产出(TTS_STARTED==1), 实际 {stats.tts_started}"
    assert final_state in ("idle", "listening"), \
        f"断言6失败: 应从 SPEAKING 恢复, 实际 {final_state}"

    # ── 3. 下一句还能说（未饿死）──
    ok = _run_second_sentence(tts, controller)
    assert ok, "断言7失败: 第二句应能再次失败并恢复（系统未饿死）"

    cancel.cancel()
    tts.stop()
    controller.shutdown()

    print("\n===== CONNECTION_CLOSED PASS =====")
    print(f"  TTS_STARTED= {stats.tts_started} (恰 1)")
    print(f"  TTS_FAILED = {stats.tts_failed} (恰 1, reason=connection_closed)")
    print(f"  TTS_DONE   = {stats.tts_done} (必须 0)")
    print(f"  DONE+FAILED= {stats.tts_done + stats.tts_failed} (不变量 =1)")
    print(f"  final state= {final_state} (已恢复监听)")
    return 0


def _run_second_sentence(tts, controller):
    from utils.queues import SentenceQueue
    stats = _Stats()
    dispatcher = controller._dispatcher
    dispatcher.register(stats)
    SentenceQueue.put(Sentence(
        text="第二句",
        conversation_id="conn-closed-test-2",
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
    return stats.tts_failed >= 1


if __name__ == "__main__":
    import traceback
    try:
        sys.exit(main())
    except Exception:
        print("===== CONNECTION_CLOSED FAIL =====")
        print(traceback.format_exc())
        sys.exit(1)
