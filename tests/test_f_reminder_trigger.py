# -*- coding: utf-8 -*-
"""Milestone F — reminder 到期触发/主动通知（RFC → GPT 裁定后实现）。

GPT 裁定后的核心：F 不只是"时间解析 + poll 查询"，而是
「持久化 deadline + crash-safe claim + 确定性任务 ID + 成功交付后确认」。

状态模型（GPT 指定，测试先行）：
  提醒 status:   pending / completed / cancelled      （区分完成与取消）
  交付流水线:    delivery_state: pending → queued → delivered
                queued 时持久化确定性 notification_task_id；
                只有通知任务 SUCCEEDED 才写 delivered + notified_at。
                重启发现 queued 未完成 → 重新提交同一 task id，Scheduler 去重。

触发架构（依赖倒置，不硬编码进 poll）：
  ReminderTrigger.tick(now) 由 heartbeat 在 scheduler.poll() 前调用。
  ReminderTrigger 负责：查询并 claim 到期 reminder → 构造 SYSTEM 级内部通知
  任务（绕过 Planner，避免递归 set_reminder）→ 提交 Scheduler → 监听终态更新
  delivery_state。Scheduler 不认识 reminders.json，不 import reminder 工具。

验收（GPT 14 条的子集，本文件覆盖状态机/触发/去重/崩溃恢复/原子落盘；
解析器 + 真实离线闭环单独在 test_f_parser 和 test_f_live_loop）：
  1. 到期前不创建通知任务
  2. 到期后只产生一个确定性 notification_task_id
  3. 连续 tick 不重复提交
  4. 重启后 pending 正常触发（pending 未 claim → 重启后仍可触发）
  5. queued 后、delivered 前崩溃 → 重启恢复：重新提交同一 task id
  6. 提交后、delivered 前崩溃 → 重启不产生第二个逻辑任务（同 id 去重）
  7. 只有通知任务 SUCCEEDED 才标记 delivered
  8. cancelled reminder 不触发
  9. 多个同时到期按 due_at, created_at, id 确定性排序
  10. 任意时刻 voice_owner <= 1，不抢占当前 Voice
  11. 通知路径不调用 DeepSeek、不产生新的 reminder
  12. JSON 更新用临时文件 + os.replace 原子落盘

不动 Runtime / Controller / audio。不 import 真实 DeepSeek。
"""
import os
import json
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from brain.reminder_trigger import SchedulerDeliverySink
from tools.reminder import Reminder


# ── 小的确定性时钟（注入 now，测试可控推进）─────────────────────────

class FakeClock:
    def __init__(self, start=1000.0):
        self._t = start

    def now(self) -> float:
        return self._t

    def advance(self, delta: float):
        self._t += delta


# ── 极简 TaskSource 替身：capture 被提交的任务，不改 Scheduler ──────
class RecordingTaskSink:
    """替身：记录 tick 提交的通知任务 id，不真的驱动 Scheduler。

    用于验证去重/确定性 id/提交次数，而不用拉起完整 Scheduler。
    """
    def __init__(self):
        self.submitted: list[str] = []

    def submit_notification(self, task_id: str) -> None:
        self.submitted.append(task_id)


def _make_reminder(tmp_path, **overrides):
    r = Reminder(store_path=str(tmp_path / "reminders.json"))
    base = {
        "id": "rm-test1", "text": "交电费", "when_text": "in 5 minutes",
        "due_at": FakeClock().now() + 5, "status": "pending",
        "delivery_state": "pending", "notification_task_id": None,
        "created_at": "2026-08-04T00:00:00Z", "notified_at": None,
    }
    base.update({k: v for k, v in overrides.items()})
    r._write([base])
    return r


def _due_soon(r, clock, delta=0.1):
    """造一条已到期 (due_at <= clock.now) 的 pending reminder。"""
    items = r._read()
    for it in items:
        it["due_at"] = clock.now() - delta
        it["status"] = "pending"
    r._write(items)
    return items[0]


class TestReminderStateModel:
    def test_set_creates_pending_state(self, tmp_path):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        out = r.set_reminder("交电费", when_text="tomorrow 9am", due_at=2000.0)
        items = r._read()
        assert len(items) == 1
        it = items[0]
        assert it["status"] == "pending"
        assert it["delivery_state"] == "pending"
        assert it["due_at"] == 2000.0      # 归一化时间戳落盘
        assert it["notification_task_id"] is None
        assert it["notified_at"] is None
        assert "交电费" in out

    def test_completed_and_cancelled_are_distinct(self, tmp_path):
        # 完成与取消是不同终态，不能用同一个 done 标记
        r = Reminder(store_path=str(tmp_path / "r.json"))
        r.set_reminder("a", when_text="x", due_at=None)
        r.set_reminder("b", when_text="x", due_at=None)
        items = r._read()
        r.complete_reminder(items[0]["id"])
        r.cancel_reminder(items[1]["id"])
        after = {it["id"]: it["status"] for it in r._read()}
        assert after[items[0]["id"]] == "completed"
        assert after[items[1]["id"]] == "cancelled"

    def test_cancelled_does_not_trigger(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        _due_soon(r, clock)
        # cancelled → 即使到期也不出现在 due
        items = r._read()
        items[0]["status"] = "cancelled"
        r._write(items)
        due = r.due_reminders(clock.now())
        assert due == []

    def test_due_reminders_only_return_due_and_not_notified(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        # 未到期
        assert r.due_reminders(clock.now()) == []
        # 到期
        _due_soon(r, clock)
        due = r.due_reminders(clock.now())
        assert len(due) == 1 and due[0]["id"] == "rm-test1"
        # 已 delivered → 不再返回
        items = r._read()
        items[0]["delivery_state"] = "delivered"
        r._write(items)
        assert r.due_reminders(clock.now()) == []

    def test_deterministic_ordering_by_due_then_created_then_id(self, tmp_path, clock):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        base = {"text": "t", "when_text": "x", "status": "pending",
                "delivery_state": "pending", "notification_task_id": None,
                "notified_at": None}
        rows = [
            {"id": "rm-c", "due_at": clock.now() - 2, "created_at": "2026-08-04T00:00:01Z"},
            {"id": "rm-a", "due_at": clock.now() - 2, "created_at": "2026-08-04T00:00:00Z"},
            {"id": "rm-b", "due_at": clock.now() - 1, "created_at": "2026-08-04T00:00:00Z"},
            {"id": "rm-d", "due_at": clock.now() + 9, "created_at": "2026-08-04T00:00:00Z"},
        ]
        for i, row in enumerate(rows):
            rows[i] = dict(base, **row)
        r._write(rows)
        due_ids = [it["id"] for it in r.due_reminders(clock.now())]
        # 排序：due_at 升序(数值小=更早到期在前)；同 due_at 按 created_at；再同按 id
        # rm-a/rm-c due=-2(最早) → created 00:00:00(rm-a) 先于 00:00:01(rm-c)；
        # rm-b due=-1(次早) 最后。
        assert due_ids == ["rm-a", "rm-c", "rm-b"]


class TestDeliveryPipeline:
    def test_playback_ack_stays_inflight_until_durable_update_finishes(self):
        """The reminder loop must not reclaim a notification mid-ACK."""
        entered_store = threading.Event()
        allow_store_to_finish = threading.Event()

        class BlockingTrigger:
            def on_delivery_finished(self, reminder_id, success):
                entered_store.set()
                assert allow_store_to_finish.wait(timeout=2)

        sink = SchedulerDeliverySink()
        task_id = "ntf-rm-race"
        sink._awaiting_playback[task_id] = (BlockingTrigger(), "rm-race")

        worker = threading.Thread(
            target=sink.complete_playback,
            args=(task_id, True),
        )
        worker.start()
        assert entered_store.wait(timeout=2)
        assert sink.is_inflight(task_id), (
            "PLAYBACK_DONE must remain inflight until delivered is durable"
        )
        allow_store_to_finish.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        assert not sink.is_inflight(task_id)

    def test_mark_queued_assigns_deterministic_task_id(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        _due_soon(r, clock)
        rid = r._read()[0]["id"]
        # claim → queued + 确定性 task id（调用两次得同一 id）
        t1 = r.claim_for_delivery(rid, clock.now())
        t2 = r.claim_for_delivery(rid, clock.now())  # 已 queued，返回同一 id（恢复用）
        assert t1 is not None
        assert t2 == t1          # 确定性 + crash-safe：重启仍重算同一 id，供 sink 去重
        # 确定性：同一 reminder 的 task id 可重算
        assert r.notification_task_id(rid) == t1

    def test_delivered_only_after_success(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        _due_soon(r, clock)
        rid = r._read()[0]["id"]
        tid = r.claim_for_delivery(rid, clock.now())
        # 通知任务尚未 SUCCEEDED → 不能标 delivered
        r.complete_delivery(rid, success=False)
        it = {x["id"]: x for x in r._read()}[rid]
        assert it["delivery_state"] == "queued"     # 仍 queued，可重试
        assert it["notified_at"] is None
        # SUCCEEDED → delivered
        r.complete_delivery(rid, success=True)
        it = {x["id"]: x for x in r._read()}[rid]
        assert it["delivery_state"] == "delivered"
        assert it["notified_at"] is not None

    def test_restart_resumes_queued_same_task_id(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        _due_soon(r, clock)
        rid = r._read()[0]["id"]
        tid = r.claim_for_delivery(rid, clock.now())
        # 模拟重启：全新实例读同一 store
        r2 = Reminder(store_path=r._path)
        # queued 未 delivered → due_reminders 仍应回报（供重新提交同一 task id）
        due = r2.due_reminders(clock.now())
        assert len(due) == 1
        # 重新 claim 返回同一个确定性 task id（去重关键）
        assert r2.notification_task_id(due[0]["id"]) == tid

    def test_completed_delivery_not_reclaimed(self, tmp_path, clock):
        r = _make_reminder(tmp_path)
        _due_soon(r, clock)
        rid = r._read()[0]["id"]
        r.claim_for_delivery(rid, clock.now())
        r.complete_delivery(rid, success=True)
        # delivered 后不应再 claim
        assert r.claim_for_delivery(rid, clock.now()) is None
        assert r.due_reminders(clock.now()) == []


class TestParsedIntegration:
    def test_valid_parses_sets_due_at(self, tmp_path):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        out = r.set_reminder_parsed("交电费", "in 5 minutes", now=1000.0)
        items = r._read()
        assert len(items) == 1
        assert items[0]["due_at"] is not None      # 解析出到期时间戳
        assert items[0]["due_at"] == 1300.0        # 1000 + 300
        assert "已设置" in out

    def test_ambiguous_does_not_save(self, tmp_path):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        out = r.set_reminder_parsed("交电费", "明天下午", now=1000.0)
        assert r._read() == []                       # 不落盘（fail-closed）
        assert "无法确定" in out
        assert "TIME_AMBIGUOUS" in out

    def test_iso_sets_due_at(self, tmp_path):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        r.set_reminder_parsed("开会", "2026-08-05T13:00:00Z", now=1000.0)
        it = r._read()[0]
        assert it["due_at"] is not None


class TestAtomicPersist:
    def test_write_is_atomic_replace(self, tmp_path):
        r = Reminder(store_path=str(tmp_path / "r.json"))
        r.set_reminder("a", when_text="x", due_at=None)
        items = r._read()
        r.complete_reminder(items[0]["id"])
        # 落盘文件可被 JSON 解析且无临时残留
        files = os.listdir(tmp_path)
        assert "r.json" in files
        assert not any(f.startswith("r.json.") for f in files)  # 无 tmp 残留
        with open(r._path, encoding="utf-8") as f:
            json.load(f)

    def test_corrupt_store_fails_safe(self, tmp_path):
        p = str(tmp_path / "r.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{ not valid json")
        r = Reminder(store_path=p)
        assert r._read() == []   # fail-safe，不崩溃


# ── fixture / 命名习惯适配现有测试 ──────────────────────────────────
@pytest.fixture()
def clock():
    return FakeClock()
