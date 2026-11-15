"""Controller 状态机测试（GPT 2026-08-05 更新到同步 barge-in 契约）。

新契约（barge-in）：
    SPEAKING → INTERRUPTING（瞬态）→ 同步广播 INTERRUPT → LISTENING
调用 on_vad_trigger() 返回后最终状态 = LISTENING（不是 INTERRUPTING）。

旧测试断言"返回后停在 INTERRUPTING"已过时 —— 那只是函数内部瞬态。
"""
import sys
sys.path.insert(0, '.')
import pytest

from controller import ConversationController, RuntimeState
from runtime.control_dispatcher import ControlDispatcher
from utils.payloads import RuntimeEvent


class FakeDispatcher:
    """记录 broadcast 事件的次数，供断言。"""

    def __init__(self):
        self.counts = {}
        self.states_at_interrupt = []  # broadcast(INTERRUPT) 时 controller 的 state

    def register(self, listener):
        self.listener = listener

    def unregister(self, listener):
        pass

    def broadcast(self, event, payload=None):
        self.counts[event] = self.counts.get(event, 0) + 1
        if event == RuntimeEvent.INTERRUPT:
            self.states_at_interrupt.append(payload.get("_capture_state"))


def _to_speaking(ctrl):
    ctrl.start_conversation()
    ctrl.on_vad_timeout()      # → PROCESSING
    ctrl.on_first_sentence()   # → SPEAKING


def _reach_speaking_and_barge(payload):
    """构造到 SPEAKING 并触发一次 barge-in，返回 (ctrl, dispatcher)。"""
    disp = FakeDispatcher()
    # 通过事件 payload 回传 state 快照：在 broadcast 拦截处读不到 controller，
    # 改由 on_vad_trigger 广播前已 transition 到 INTERRUPTING，broadcast 仍在同锁内序列，
    # 我们用 payload 携带（见下方 test 的 hack：直接验证终态 + 计数即可）
    ctrl = ConversationController(dispatcher=disp)
    _to_speaking(ctrl)
    return ctrl, disp


def test_barge_in_returns_to_listening_and_broadcasts_once():
    """barge-in 后最终 LISTENING；INTERRUPT 广播 1 次；不 RESET_VAD 不 FLUSH_PCM。"""
    disp = FakeDispatcher()
    ctrl = ConversationController(dispatcher=disp)
    _to_speaking(ctrl)
    assert ctrl.state == RuntimeState.SPEAKING

    ctrl.on_vad_trigger()

    # 最终状态必须是 LISTENING（同步瞬态已回）
    assert ctrl.state == RuntimeState.LISTENING, \
        f"on_vad_trigger 返回后应为 LISTENING，实际 {ctrl.state.value}"

    # INTERRUPT 恰好广播 1 次（中断命令）
    assert disp.counts.get(RuntimeEvent.INTERRUPT) == 1, \
        f"INTERRUPT 应广播 1 次，实际 {disp.counts.get(RuntimeEvent.INTERRUPT)}"
    # START_LISTEN 累计 2 次：1 次来自 start_conversation(_to_speaking)，1 次来自恢复聆听
    assert disp.counts.get(RuntimeEvent.START_LISTEN) == 2, \
        f"START_LISTEN 应累计 2（setup 1 + barge 恢复 1），实际 {disp.counts.get(RuntimeEvent.START_LISTEN)}"
    # barge-in 不 RESET_VAD（保留用户开口帧）
    assert disp.counts.get(RuntimeEvent.RESET_VAD, 0) == 0, \
        "barge-in 不应 RESET_VAD（会删用户开口前半句）"
    # 不再重复 FLUSH_PCM（INTERRUPT 已含 flush）
    assert disp.counts.get(RuntimeEvent.FLUSH_PCM, 0) == 0, \
        "不应重复 FLUSH_PCM（INTERRUPT 已含 player flush）"


def test_barge_in_preserves_speech_frames_signal():
    """验证 controller 在 interrupt 广播时处于 INTERRUPTING 瞬态。

    用 monkeypatch 在 on_interrupt_done 前拦截 state —— 通过子类化更稳：
    on_vad_trigger 里 transition(INTERRUPTING) → broadcast(INTERRUPT) → on_interrupt_done，
    因此在 broadcast(INTERRUPT) 那个时刻 state 必须是 INTERRUPTING。
    """
    seen = {}

    class CtrlProbe(ConversationController):
        def __init__(self, dispatcher=None):
            super().__init__(dispatcher=dispatcher)
            self._seen_interrupt_state = None

        def on_interrupt_done(self):
            # 在真正 done 之前，state 应该是 INTERRUPTING（broadcast 后、done 前）
            self._seen_interrupt_state = self.state
            super().on_interrupt_done()

    ctrl = CtrlProbe()
    _to_speaking(ctrl)
    ctrl.on_vad_trigger()

    # broadcast(INTERRUPT) 与 on_interrupt_done 之间 state 为 INTERRUPTING（瞬态可见）
    assert ctrl._seen_interrupt_state == RuntimeState.INTERRUPTING, \
        f"中断瞬态应为 INTERRUPTING，实际 {ctrl._seen_interrupt_state.value if ctrl._seen_interrupt_state else None}"
    assert ctrl.state == RuntimeState.LISTENING


def test_barge_in_then_continue_conversation():
    """打断恢复后能继续正常对话。"""
    disp = FakeDispatcher()
    ctrl = ConversationController(dispatcher=disp)
    _to_speaking(ctrl)
    ctrl.on_vad_trigger()
    assert ctrl.state == RuntimeState.LISTENING

    # 用户继续说完 → 新一轮
    ctrl.on_vad_timeout()      # → PROCESSING
    ctrl.on_first_sentence()   # → SPEAKING
    assert ctrl.state == RuntimeState.SPEAKING
    ctrl.on_tts_eos()          # → 仍保持 SPEAKING（合成结束≠播放结束）
    assert ctrl.state == RuntimeState.SPEAKING
    ctrl.on_playback_done()    # → LISTENING
    assert ctrl.state == RuntimeState.LISTENING


def test_idle_ignores_vad_trigger():
    """IDLE 时 VAD 触发被忽略（无状态变化）。"""
    ctrl = ConversationController()
    ctrl.on_vad_trigger()
    assert ctrl.state == RuntimeState.IDLE


def test_shutdown_locks():
    """Shutdown 后忽略 VAD/start。"""
    ctrl = ConversationController()
    ctrl.start_conversation()
    ctrl.shutdown()
    assert ctrl.state == RuntimeState.SHUTDOWN
    ctrl.on_vad_trigger()
    assert ctrl.state == RuntimeState.SHUTDOWN
    ctrl.start_conversation()
    assert ctrl.state == RuntimeState.SHUTDOWN


def test_stale_tts_done_ignored_after_barge_in():
    """打断后旧 TTS_DONE 乱序到达 → LISTENING 态忽略，不改回 IDLE。"""
    disp = FakeDispatcher()
    ctrl = ConversationController(dispatcher=disp)
    _to_speaking(ctrl)
    ctrl.on_vad_trigger()
    assert ctrl.state == RuntimeState.LISTENING
    # 旧 TTS_DONE（成功路径）在 LISTENING 态应被 _finish_tts 守卫忽略
    ctrl.on_tts_eos()
    assert ctrl.state == RuntimeState.LISTENING, \
        "barge-in 后旧 TTS_DONE 不得把 LISTENING 改回 IDLE"


def test_path_a_normal_conversation():
    """正常对话 IDLE→LISTENING→PROCESSING→SPEAKING→LISTENING。"""
    ctrl = ConversationController()
    assert ctrl.state == RuntimeState.IDLE
    ctrl.start_conversation()
    assert ctrl.state == RuntimeState.LISTENING
    ctrl.on_vad_timeout()
    assert ctrl.state == RuntimeState.PROCESSING
    ctrl.on_first_sentence()
    assert ctrl.state == RuntimeState.SPEAKING
    ctrl.on_tts_eos()
    assert ctrl.state == RuntimeState.SPEAKING  # 合成结束仍播放
    ctrl.on_playback_done()
    assert ctrl.state == RuntimeState.LISTENING


def test_second_turn_can_enter_processing_after_playback_done():
    """上一轮播完后，下一轮 VAD 必须能立即进入 PROCESSING。"""
    ctrl = ConversationController()
    _to_speaking(ctrl)
    ctrl.on_playback_done()
    assert ctrl.state == RuntimeState.LISTENING

    ctrl.on_vad_timeout()
    assert ctrl.state == RuntimeState.PROCESSING


def test_proactive_output_reserves_channel_before_tts_started():
    """提醒必须先 LISTENING→PROCESSING，随后首帧才能合法进入 SPEAKING。"""
    disp = FakeDispatcher()
    ctrl = ConversationController(dispatcher=disp)
    ctrl.start_conversation()

    assert ctrl.begin_proactive_output("ntf-123") is True
    assert ctrl.state == RuntimeState.PROCESSING
    assert ctrl.conversation_id == "ntf-123"
    assert disp.counts.get(RuntimeEvent.STOP_LISTEN) == 1

    ctrl.on_control_event(RuntimeEvent.TTS_STARTED, {"conversation_id": "ntf-123"})
    assert ctrl.state == RuntimeState.SPEAKING
    assert disp.counts.get(RuntimeEvent.MUTE_VAD) == 1

    ctrl.on_control_event(RuntimeEvent.PLAYBACK_DONE, {"conversation_id": "ntf-123"})
    assert ctrl.state == RuntimeState.LISTENING


def test_proactive_output_refuses_when_voice_not_listening():
    ctrl = ConversationController()
    assert ctrl.begin_proactive_output("ntf-idle") is False
    ctrl.start_conversation()
    ctrl.on_vad_timeout()
    assert ctrl.state == RuntimeState.PROCESSING
    assert ctrl.begin_proactive_output("ntf-busy") is False
    assert ctrl.conversation_id != "ntf-busy"
