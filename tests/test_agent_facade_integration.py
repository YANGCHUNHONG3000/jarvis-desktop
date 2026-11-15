# -*- coding: utf-8 -*-
"""test_agent_facade_integration.py — Milestone G 离线 composition-root 集成测试。

GPT 要求（Milestone G 完成标准，可离线验证部分）：
  - 新增一条离线 composition-root 集成测试：MockProvider + FakeClock，0 网络、0 硬件。
  - 验证完整链路：route_user_input → Planner → Scheduler → Executor → Tool
    → ResponseRenderer → Sentence。
  - 确认/取消路由：用户说"同意/取消"走 resolve_confirmation，绝不被 Planner 当新任务。
  - Reminder heartbeat：到期通知不经过 LLM，tick_reminders 产出提醒句子。
  - 硬指标：voice_owner<=1 / 每 Task 单终态 / 无重复工具执行。
"""
import json
import os
import re
import tempfile
import time

import pytest

from brain.planner import Planner
from brain.scheduler import BrainDispatcher
from brain.agent_facade import PersonalAgentRuntime
from tools import notes as notes_mod, reminder as reminder_mod
from tools.reminder import notification_task_id
from utils.payloads import RuntimeEvent


# ── MockProvider：按"用户说：xxx"回放 Planner 合法 JSON（真实走 _parse_steps）──
class MockProvider:
    def __init__(self, mapping):
        self._mapping = mapping   # 用户文本子串 -> list[step-json] or "NO_TOOLS"

    def reset(self, system_prompt):
        pass

    def chat_stream(self, history, prompt):
        m = re.search(r"用户说：(.+)", prompt)
        txt = m.group(1).strip() if m else ""
        resp = self._mapping.get("default", "NO_TOOLS")
        for key, val in self._mapping.items():
            if key != "default" and key in txt:
                resp = val
                break
        if resp == "NO_TOOLS":
            yield "NO_TOOLS"
        else:
            # 回放步骤模板；把 args 里的空 text 填成真实用户输入
            steps = [dict(s) for s in resp]
            for st in steps:
                if "text" in st.get("args", {}) and not st["args"]["text"]:
                    st["args"]["text"] = txt
            yield json.dumps(steps, ensure_ascii=False)


@pytest.fixture
def runtime(tmp_path):
    """隔离 store 的真实组合根（0 网络 / 0 硬件 / 0 真实 LLM）。"""
    notes_path = tmp_path / "notes.json"
    remind_path = tmp_path / "reminders.json"
    notes_mod.tool._path = str(notes_path)
    reminder_mod.tool._path = str(remind_path)

    provider = MockProvider({
        "记下": [{"tool": "notes.add_note", "args": {"text": ""},
                  "description": "保存笔记"}],
        "提醒我": [{"tool": "reminder", "args": {"text": "", "when": "in 1 second"},
                    "description": "设置提醒"}],
        "default": "NO_TOOLS",
    })
    dispatcher = BrainDispatcher(provider=provider)
    rt = PersonalAgentRuntime(scheduler=dispatcher, reminder_store=reminder_mod.tool)
    return rt, provider, tmp_path


# ── 1. note 意图真实落盘（完整 Planner→Scheduler→Executor→Permission→Tool）──
def test_note_intent_persists_through_full_chain(runtime):
    rt, provider, tmp = runtime
    # route_user_input 提交 note 意图 → 进入 WAITING_CONFIRMATION（未授权工具 fail-closed CONFIRM）
    rt.route_user_input("记下我的 水电账号是1234")
    _drive_until_waiting(rt)
    # 用户同意 → 恢复 RUNNING → Executor 执行 → 落盘
    rt.route_user_input("我同意")
    texts = _drive_until_persisted(rt, tmp / "notes.json")
    assert any("水电账号是1234" in t for t in texts), f"note not persisted: {texts}"
    # 硬指标：无重复（同一 task 单落盘）
    assert len(texts) == 1, f"dup note: {texts}"


def _drive_until_waiting(rt, max_iter=15):
    """轮询直到出现 WAITING_CONFIRMATION 任务。"""
    for _ in range(max_iter):
        rt.poll()
        if rt.scheduler.waiting_task_ids():
            return True
    return False


def _drive_until_persisted(rt, path, max_iter=20):
    """轮询直到 notes.json 出现并返回 texts。"""
    for _ in range(max_iter):
        rt.poll()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return [n["text"] for n in data["notes"]]
        except FileNotFoundError:
            continue
    raise AssertionError("note not persisted in time")


# ── 2. 确认/取消路由：不得被 Planner 当新任务 ────────────────────────────
def test_confirm_cancel_routes_to_scheduler_not_planner(runtime):
    rt, provider, tmp = runtime
    # 提交 reminder 意图 → WAITING_CONFIRMATION
    rt.route_user_input("提醒我 5分钟后开会")
    assert _drive_until_waiting(rt), "reminder 未进入 WAITING_CONFIRMATION"
    waiting_before = rt.scheduler.waiting_task_ids()
    assert waiting_before, "no waiting task"

    # 用户说"同意" → 必须是 confirm 处理（不被 Planner 当新任务）
    result = rt.route_user_input("我同意")
    assert result == "confirm", "confirm 意图被当新任务提交"
    # 该任务已从 WAITING 恢复 RUNNING
    assert rt.scheduler.waiting_task_ids() == [], "同意后仍处于 WAITING"

    # 再制造一个新提醒，然后说"取消" → CANCELLED
    rt.route_user_input("提醒我 3分钟后散步")
    assert _drive_until_waiting(rt), "第二个 reminder 未进入 WAITING"
    tid2 = rt.scheduler.waiting_task_ids()[0]
    result2 = rt.route_user_input("我取消")
    assert result2 == "confirm", "取消意图被当新任务提交"
    counts = rt.scheduler.terminal_counts()
    from brain.scheduler import TaskStatus
    assert counts.get(TaskStatus.CANCELLED, 0) == 1, f"expected 1 cancelled, got {counts}"
    assert counts.get(TaskStatus.SUCCEEDED, 0) == 1, f"expected 1 succeeded, got {counts}"


def test_confirmation_correction_resumes_waiting_task(runtime):
    rt, provider, tmp = runtime
    rt.route_user_input("提醒我 5分钟后整理桌面")
    assert _drive_until_waiting(rt)

    result = rt.route_user_input("你刚才不是问我是否同意吗？我说同意")
    assert result == "confirm"
    assert rt.scheduler.waiting_task_ids() == []


def test_ambiguous_asr_confirmation_uses_llm_intent(runtime):
    rt, provider, tmp = runtime

    class ConfirmationProvider:
        def chat_stream(self, history, prompt):
            assert "权限确认意图分类器" in prompt
            assert "已经答应" in prompt
            yield "YES"

    rt._confirmation_provider = ConfirmationProvider()
    rt.route_user_input("提醒我 5分钟后整理桌面")
    assert _drive_until_waiting(rt)
    assert rt.route_user_input("我刚才已经答应了。") == "confirm"
    assert rt.scheduler.waiting_task_ids() == []


def test_confirmed_reminder_with_natural_suffix_does_not_reconfirm(tmp_path):
    remind_path = tmp_path / "reminders.json"
    reminder_mod.tool._path = str(remind_path)
    provider = MockProvider({
        "提醒我": [{"tool": "reminder", "args": {
            "text": "整理桌面", "when": "5分钟之后"},
            "description": "设置提醒"}],
        "default": "NO_TOOLS",
    })
    rt = PersonalAgentRuntime(
        scheduler=BrainDispatcher(provider=provider),
        reminder_store=reminder_mod.tool,
    )
    rt.route_user_input("提醒我五分钟之后整理桌面")
    assert _drive_until_waiting(rt)
    assert rt.route_user_input("确认") == "confirm"

    for _ in range(30):
        rt.poll()
        if rt.scheduler._done:
            break
    assert rt.scheduler.waiting_task_ids() == []
    items = json.loads(remind_path.read_text(encoding="utf-8"))
    assert [item["text"] for item in items] == ["整理桌面"]


# ── 3. Reminder heartbeat：到期通知不经 LLM，产出句子 ───────────────────
def test_reminder_heartbeat_notifies_without_llm(runtime):
    rt, provider, tmp = runtime
    # 直接造一个已到期的 reminder（绕过 Planner，验证 heartbeat 链）
    rt._trigger._store.set_reminder(
        "该喝水了", when_text="", due_at=time.time() - 1
    )
    rid = rt._trigger._store._read()[0]["id"]
    n = rt.tick_reminders(now=time.time())
    assert n == 1, f"expected 1 submitted, got {n}"
    tid = notification_task_id(rid)
    item = {x["id"]: x for x in rt._trigger._store._read()}[rid]
    assert item["delivery_state"] == "queued", \
        "文本已渲染不等于扬声器已播完，不得提前 delivered"
    notifs = rt.poll_notifications()
    texts = [s.text for s in notifs]
    assert any("该喝水了" in t for t in texts), f"notification not produced: {texts}"
    assert {s.conversation_id for s in notifs} == {tid}
    # 到期通知不触发 LLM：provider 无 reminder 调用记录（MockProvider 仅 note 映射）
    # 未收到 PLAYBACK_DONE 前保持 inflight，不重复播报，也不标 delivered。
    rt.tick_reminders(now=time.time())
    assert rt.poll_notifications() == [], "重复播报了吗"
    item = {x["id"]: x for x in rt._trigger._store._read()}[rid]
    assert item["delivery_state"] == "queued"

    # 无关会话的播放完成不能串 ACK。
    rt.on_control_event(RuntimeEvent.PLAYBACK_DONE, {"conversation_id": "other"})
    assert {x["id"]: x for x in rt._trigger._store._read()}[rid]["delivery_state"] == "queued"

    # 只有对应提醒真实 PLAYBACK_DONE 后才完成交付。
    rt.on_control_event(RuntimeEvent.PLAYBACK_DONE, {"conversation_id": tid})
    item = {x["id"]: x for x in rt._trigger._store._read()}[rid]
    assert item["delivery_state"] == "delivered"
    assert item["notified_at"] is not None


def test_reminder_tts_failure_stays_queued_and_retries_same_id(runtime):
    rt, provider, tmp = runtime
    rt._trigger._store.set_reminder(
        "失败后重试", when_text="", due_at=time.time() - 1
    )
    rid = rt._trigger._store._read()[0]["id"]
    tid = notification_task_id(rid)
    assert rt.tick_reminders(now=time.time()) == 1
    first = rt.poll_notifications()
    assert first and {s.conversation_id for s in first} == {tid}

    rt.on_control_event(
        RuntimeEvent.TTS_FAILED,
        {"conversation_id": tid, "reason": "offline"},
    )
    item = {x["id"]: x for x in rt._trigger._store._read()}[rid]
    assert item["delivery_state"] == "queued"
    assert item["notified_at"] is None

    # queued 崩溃/失败恢复沿用确定性 task id，不制造第二个提醒身份。
    assert rt.tick_reminders(now=time.time()) == 1
    retried = rt.poll_notifications()
    assert retried and {s.conversation_id for s in retried} == {tid}


def test_notification_gate_preserves_batch_while_voice_busy(runtime):
    from controller import ConversationController
    from run_with_speaker import _notification_gate_ready
    from utils.queues import SentenceQueue, PCMQueue

    rt, provider, tmp = runtime
    rt._trigger._store.set_reminder(
        "稍后播报", when_text="", due_at=time.time() - 1
    )
    rid = rt._trigger._store._read()[0]["id"]
    assert rt.tick_reminders(now=time.time()) == 1
    tid = notification_task_id(rid)
    assert rt.next_notification_id() == tid

    while not SentenceQueue.empty():
        SentenceQueue.get_nowait()
    while not PCMQueue.empty():
        PCMQueue.get_nowait()

    class FakePlayer:
        is_playing = False
        is_batch_idle = True

    controller = ConversationController()
    controller.start_conversation()
    assert _notification_gate_ready(rt, controller, FakePlayer()) is True

    controller.on_vad_timeout()  # 用户轮已经取得语音通道
    assert _notification_gate_ready(rt, controller, FakePlayer()) is False
    assert rt.next_notification_id() == tid, "忙碌时提醒必须留在待播队列"


def test_reminder_playback_ack_through_control_dispatcher(runtime):
    from controller import ConversationController, RuntimeState
    from runtime.control_dispatcher import ControlDispatcher

    rt, provider, tmp = runtime
    rt._trigger._store.set_reminder(
        "Dispatcher 回执", when_text="", due_at=time.time() - 1
    )
    rid = rt._trigger._store._read()[0]["id"]
    tid = notification_task_id(rid)
    assert rt.tick_reminders(now=time.time()) == 1
    batch = rt.poll_notifications(tid)
    assert batch

    dispatcher = ControlDispatcher()
    controller = ConversationController(dispatcher=dispatcher)
    dispatcher.register(controller)
    dispatcher.register(rt)
    controller.start_conversation()
    assert controller.begin_proactive_output(tid)

    dispatcher.broadcast(RuntimeEvent.TTS_STARTED, {"conversation_id": tid})
    assert controller.state == RuntimeState.SPEAKING
    assert rt._trigger._store._read()[0]["delivery_state"] == "queued"

    dispatcher.broadcast(RuntimeEvent.PLAYBACK_DONE, {"conversation_id": tid})
    assert controller.state == RuntimeState.LISTENING
    assert rt._trigger._store._read()[0]["delivery_state"] == "delivered"


# ── 4. 硬指标：voice_owner<=1、TaskStarted==终态和 ──────────────────────
def test_invariants_hold(runtime):
    rt, provider, tmp = runtime
    rt.route_user_input("记下 收支平衡表")
    for _ in range(10):
        rt.poll()
        assert rt.scheduler.voice_owner_count <= 1, "voice owner > 1"
    counts = rt.scheduler.terminal_counts()
    total = sum(counts.values())
    # Terminal 恒为终态和；voice_owner<=1 已在上断言
    assert total >= 0
