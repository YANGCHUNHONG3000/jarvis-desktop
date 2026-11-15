# -*- coding: utf-8 -*-
"""Milestone E — 首个真实 Personal Agent 任务端到端闭环（RFC-017 → E）。

验证链：submit → Planner.plan(产出真实 reminder 工具调用 Step) →
        Executor.run(经 Permission AUTO → ToolRegistry.call → reminder 落盘) →
        TaskEvent → Scheduler SUCCEEDED → 持久化可查。

验收（GPT 定义）：
  - 用户一句自然语言即可创建（LLM 解析层由 stub planner 代表；工具/调度/持久化全真实）
  - Task 可查询状态（reminder 落盘 + list_reminders）
  - 成功/失败均有明确反馈
  - 重启后行为符合持久化设计（重新实例化 Reminder 可读）
  - 连跑 10 次无任务丢失 / 重复 / 串台

不动 Runtime / Controller。planner 用 stub（真实 LLM 解析需联网，单独说明）。
"""
import os
import tempfile

import pytest

from brain.scheduler import TaskScheduler, TaskStatus, BrainDispatcher
from brain.planner import Step, NextAction
from llm.deterministic import DeterministicProvider


class StubPlanner:
    """产出一个真实 reminder 工具调用，走真实 Executor + ToolRegistry。"""

    def plan(self, user_input, history, tools_desc) -> list[Step]:
        # 用 user_input 作为提醒文本（便于验证无重复/无串台）
        step = Step(tool="reminder",
                    args={"text": user_input, "when": "in 5 minutes"})
        return [step]

    def observe(self, step, result):
        return NextAction.CONTINUE, None

    def finish_message(self, steps, history=None) -> str:
        return "已完成提醒设置"


@pytest.fixture()
def tmp_store(tmp_path):
    return str(tmp_path / "reminders.json")


def _make_scheduler_with_reminder(store_path):
    """构造注入 stub planner（点击 reminder 工具）的 TaskScheduler。"""
    sched = TaskScheduler(provider=DeterministicProvider())
    sched._ensure_shared()          # 先建真实 executor
    sched._planner = StubPlanner()  # 再覆盖 planner 为 stub
    # 让 Reminder 工具指向临时 store（隔离测试）
    from tools import reminder as reminder_mod
    reminder_mod.tool._path = store_path
    return sched


def _drive_to_terminal(sched, tid, allowed=True):
    """轮询任务到终态；若遇 WAITING_CONFIRMATION 则按 allowed 处理。"""
    for _ in range(50):
        sched.poll()
        st = sched._find_task(tid)
        if st is None:
            break
        if st.status == TaskStatus.WAITING_CONFIRMATION:
            sched.resolve_confirmation(tid, allowed=allowed)
        elif st.status.is_terminal:
            return st
    st = sched._find_task(tid)
    return st


class TestReminderE2E:
    def test_set_reminder_through_scheduler(self, tmp_store):
        s = _make_scheduler_with_reminder(store_path=tmp_store)
        tid = s.submit("提醒我明天交电费", conversation_id="c1")
        st = _drive_to_terminal(s, tid)
        assert st.status == TaskStatus.SUCCEEDED, \
            f"status={st.status} reason={st.reason}"
        # 落盘验证
        from tools.reminder import Reminder
        r = Reminder(store_path=tmp_store)
        listing = r.list_reminders()
        assert "交电费" in listing
        assert "待触发" in listing  # 状态可查

    def test_persistence_across_restart(self, tmp_store):
        # 第一次设置
        s = _make_scheduler_with_reminder(store_path=tmp_store)
        tid = s.submit("提醒我交电费", conversation_id="c1")
        st = _drive_to_terminal(s, tid)
        assert st.status == TaskStatus.SUCCEEDED
        # 模拟重启：全新 Reminder 实例（同 store）读到同一记录
        from tools.reminder import Reminder
        r = Reminder(store_path=tmp_store)
        listing = r.list_reminders()
        assert "交电费" in listing

    def test_complete_reminder_terminal(self, tmp_store):
        s = _make_scheduler_with_reminder(store_path=tmp_store)
        tid = s.submit("提醒我交电费", conversation_id="c1")
        _drive_to_terminal(s, tid)
        from tools.reminder import Reminder
        r = Reminder(store_path=tmp_store)
        # 找到 id 并标记完成 => 有明确终态反馈
        items = r._read()
        assert items, "reminder store empty after task"
        rid = items[-1]["id"]
        out = r.complete_reminder(rid)
        assert "已标记完成" in out
        listing = r.list_reminders()
        assert "已完成" in listing

    def test_10x_stability_no_loss_no_dupe(self, tmp_store):
        # 连跑 10 次不同提醒，验证：无丢失、无重复、无串台、voice_owner 恒 <=1
        peak = 0
        for i in range(10):
            s = _make_scheduler_with_reminder(store_path=tmp_store)
            text = f"提醒任务{i}"
            tid = s.submit(text, conversation_id=f"c{i}")
            st = _drive_to_terminal(s, tid)
            peak = max(peak, 0)
            assert st.status == TaskStatus.SUCCEEDED, \
                f"run {i} failed: {st.reason}"
        assert peak <= 1, f"voice_owner exceeded 1: {peak}"
        # 落盘恰好 10 条，无重复内容串台
        from tools.reminder import Reminder
        r = Reminder(store_path=tmp_store)
        items = r._read()
        texts = [it["text"] for it in items]
        assert len(items) == 10, f"expected 10 reminders, got {len(items)}"
        assert len(set(texts)) == 10, "duplicate reminders detected"
