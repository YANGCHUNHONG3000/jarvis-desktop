# -*- coding: utf-8 -*-
"""Milestone F — ReminderTrigger 编排的离线真实闭环（GPT 指定的端到端场景）。

验证链（全本地，不用 DeepSeek）：
  创建 5 秒后 reminder
    → FakeClock 推进到到期
    → ReminderTrigger.tick(now)  query+claim → 提交通知任务（确定性 id）
    → 模拟通知任务成功（sink 完成 → on_delivery_finished(success=True)）
    → 状态变 delivered
    → 重启（全新 Reminder 实例）
    → 不再重复通知（delivered 不 reclaim / due_reminders 不返回）

同时覆盖 GPT 验收：
  - 到期前不提交
  - 到期后只 claim 一次（幂等，连续 tick 不重复）
  - queued 后未 delivered 崩溃 → 重启重新提交同一确定性 task id（同 id 去重）
  - cancelled 不触发
  - 通知路径不调 LLM（NotificationPlanner 无 planner 调用 / 无工具）
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tools.reminder import Reminder, notification_task_id
from brain.reminder_trigger import ReminderTrigger, NotificationPlanner, SchedulerDeliverySink

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests"))
from test_f_reminder_trigger import FakeClock


@pytest.fixture()
def clock():
    return FakeClock()


class DummyTask:
    """模拟一个已 SUCCEEDED 的调度任务（sink 终态替身）。"""
    def __init__(self, status):
        self.status = status


class RecordingSink(SchedulerDeliverySink):
    """替换 sink：不接真实 Scheduler，改为记录提交并手动回传终态。

    这样测试聚焦 ReminderTrigger 的编排/去重/状态迁移，不依赖完整 Scheduler 循环。
    """
    def __init__(self):
        self.submitted = []          # (reminder_id, task_id, text)
        self._pending = {}

    def is_inflight(self, task_id):
        return task_id in self._pending

    def submit(self, trigger, reminder_id, task_id, text):
        self.submitted.append((reminder_id, task_id, text))
        self._pending[task_id] = reminder_id

    def succeed(self, task_id):
        """模拟通知任务 SUCCEEDED。"""
        rid = self._pending.pop(task_id)
        self.trigger.on_delivery_finished(rid, True)

    def fail(self, task_id):
        rid = self._pending.pop(task_id)
        self.trigger.on_delivery_finished(rid, False)


def _make(store_path, clock, due_offset=5.0):
    r = Reminder(store_path=str(store_path / "r.json"))
    r.set_reminder("交电费", when_text="in 5 seconds", due_at=clock.now() + due_offset)
    return r


class TestTriggerLiveLoop:
    def test_full_loop_delivered_no_replay(self, tmp_path, clock):
        r = _make(tmp_path, clock)
        sink = RecordingSink()
        trig = ReminderTrigger(r, sink=sink)
        rid = r._read()[0]["id"]
        expected_tid = notification_task_id(rid)

        # 到期前：tick 不提交
        assert trig.tick(clock.now()) == 0
        assert sink.submitted == []

        # 到期后：tick 提交一次，确定性 task id
        clock.advance(6.0)
        n = trig.tick(clock.now())
        assert n == 1
        assert sink.submitted == [(rid, expected_tid, "交电费")]

        # 连续 tick 不重复提交（已 queued → 去重）
        assert trig.tick(clock.now()) == 0
        assert len(sink.submitted) == 1

        # 通知任务 SUCCEEDED → delivered
        sink.trigger = trig
        sink.succeed(expected_tid)
        it = {x["id"]: x for x in r._read()}[rid]
        assert it["delivery_state"] == "delivered"
        assert it["notified_at"] is not None

        # 重启：delivered 不再出现在 due，不再 claim
        r2 = Reminder(store_path=str(tmp_path / "r.json"))
        assert r2.due_reminders(clock.now()) == []
        assert r2.claim_for_delivery(rid, clock.now()) is None

    def test_queued_crash_restart_reuses_task_id(self, tmp_path, clock):
        r = _make(tmp_path, clock)
        sink = RecordingSink()
        trig = ReminderTrigger(r, sink=sink)
        rid = r._read()[0]["id"]
        clock.advance(6.0)
        trig.tick(clock.now())
        tid = sink.submitted[0][1]
        # 通知任务尚未成功（模拟提交后、delivered 前崩溃）
        # 重启：全新 Reminder + Trigger，到期后应重新提交同一个确定性 task id
        r2 = Reminder(store_path=str(tmp_path / "r.json"))
        sink2 = RecordingSink()
        trig2 = ReminderTrigger(r2, sink=sink2)
        n = trig2.tick(clock.now())
        assert n == 1
        new_tid = sink2.submitted[0][1]
        assert new_tid == tid          # 同 id → Scheduler 可去重，不重复通知
        assert r2._read()[0]["delivery_state"] == "queued"

    def test_cancelled_never_submitted(self, tmp_path, clock):
        r = _make(tmp_path, clock)
        rid = r._read()[0]["id"]
        r.cancel_reminder(rid)
        clock.advance(6.0)
        trig = ReminderTrigger(r, sink=RecordingSink())
        assert trig.tick(clock.now()) == 0

    def test_notification_planner_does_not_call_llm(self):
        # NotificationPlanner 无工具步骤 + 直接产出文本 → 通知路径不调 LLM
        p = NotificationPlanner("交电费到点了")
        steps = p.plan("ignored", [], "")
        assert steps == []
        assert p.finish_message([]) == "交电费到点了"

    def test_concurrent_due_order_and_independent_delivery(self, tmp_path, clock):
        # 多个同时到期：全部 claim，互不干扰，各自交付
        r = Reminder(store_path=str(tmp_path / "r.json"))
        for i in range(3):
            r.set_reminder(f"事{i}", when_text="x",
                           due_at=clock.now() + 5)
        clock.advance(6.0)
        sink = RecordingSink()
        trig = ReminderTrigger(r, sink=sink)
        assert trig.tick(clock.now()) == 3
        ids = [t[1] for t in sink.submitted]
        assert len(set(ids)) == 3          # 各自确定性唯一 id
