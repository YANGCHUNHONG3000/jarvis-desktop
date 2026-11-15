# -*- coding: utf-8 -*-
"""Story-003 read-side connection: conversation must query durable truth."""
from brain.planner import Planner
from brain.scheduler import TaskScheduler, TaskStatus
from tools.affairs_query import AffairsQuery
from tools.reminder import Reminder


class FixedProvider:
    def __init__(self, reply: str):
        self.reply = reply
        self.prompts: list[str] = []

    def chat_stream(self, history, text):
        self.prompts.append(text)
        yield self.reply

    def reset(self, system_prompt):
        pass


def test_generic_todo_question_reads_pending_reminder_after_restart(tmp_path):
    path = str(tmp_path / "reminders.json")
    store = Reminder(store_path=path)
    store.set_reminder("整理电脑桌面", when_text="5分钟后", due_at=2000.0)

    # A new Tool instance represents a new Jarvis process.
    out = AffairsQuery(reminder_path=path).query("我有什么要做的？")
    assert "整理电脑桌面" in out
    assert "未完成" in out
    assert "目前还没播报" in out


def test_delivered_notification_does_not_mark_affair_completed(tmp_path):
    path = str(tmp_path / "reminders.json")
    store = Reminder(store_path=path)
    store.set_reminder("整理电脑桌面", when_text="5分钟后", due_at=1000.0)
    rid = store._read()[0]["id"]
    store.claim_for_delivery(rid, now=1000.0)
    store.complete_delivery(rid, success=True)

    out = AffairsQuery(reminder_path=path).query("我有什么要做的？")
    assert "整理电脑桌面" in out
    assert "未完成" in out
    assert "提醒已经播报" in out


def test_status_question_uses_latest_durable_record(tmp_path):
    path = str(tmp_path / "reminders.json")
    store = Reminder(store_path=path)
    store.set_reminder("交电费", when_text="10分钟后", due_at=2000.0)
    store.set_reminder("整理电脑桌面", when_text="5分钟后", due_at=1500.0)

    out = AffairsQuery(reminder_path=path).query("刚才设置成功了吗？")
    assert "整理电脑桌面" in out
    assert "交电费" not in out
    assert "确实已经保存" in out


def test_specific_affair_query_filters_other_items(tmp_path):
    path = str(tmp_path / "reminders.json")
    store = Reminder(store_path=path)
    store.set_reminder("交电费", when_text="10分钟后", due_at=2000.0)
    store.set_reminder("整理电脑桌面", when_text="5分钟后", due_at=1500.0)

    out = AffairsQuery(reminder_path=path).query("我有什么关于整理桌面的事项？")
    assert "整理电脑桌面" in out
    assert "交电费" not in out


def test_planner_sends_affair_questions_to_truth_tool():
    provider = FixedProvider(
        '[{"tool":"affairs.query","args":{"query":"我有什么要做的"},'
        '"description":"查询真实个人事务"}]'
    )
    planner = Planner(llm_provider=provider)
    steps = planner.plan("我有什么要做的？", [], "affairs.query")
    assert len(steps) == 1
    assert steps[0].tool == "affairs.query"
    assert steps[0].args["query"] == "我有什么要做的"
    assert "必须调用 affairs.query" in provider.prompts[0]


def test_plain_chat_cannot_claim_unverified_tool_success():
    provider = FixedProvider("好的，已经为您设置5分钟后的提醒，到时候我会提醒您。")
    planner = Planner(llm_provider=provider)
    assert planner.plan("确认。", [], "") == []
    out = planner.finish_message([], history=[])
    assert "不能只凭对话确认" in out
    assert "已经为您设置" not in out


def test_plain_chat_blocks_colloquial_fake_success_too():
    provider = FixedProvider("我记下了，到点我叫您。")
    planner = Planner(llm_provider=provider)
    assert planner.plan("好。", [], "") == []
    out = planner.finish_message([], history=[])
    assert "不能只凭对话确认" in out
    assert "我记下了" not in out


def test_direct_reminder_prompt_requires_tool_instead_of_chat_confirmation():
    provider = FixedProvider(
        '[{"tool":"reminder","args":{"text":"整理电脑桌面","when":"5分钟之后"},'
        '"description":"设置5分钟后提醒整理电脑桌面"}]'
    )
    planner = Planner(llm_provider=provider)
    steps = planner.plan("提醒我5分钟之后整理电脑桌面。", [], "reminder")
    assert len(steps) == 1
    assert steps[0].tool == "reminder"
    assert "必须调用 reminder" in provider.prompts[0]


def test_scheduler_returns_durable_affair_result_not_chat_guess(tmp_path, monkeypatch):
    from tools import affairs_query as affairs_mod

    path = str(tmp_path / "reminders.json")
    Reminder(store_path=path).set_reminder(
        "整理电脑桌面", when_text="5分钟后", due_at=2000.0
    )
    monkeypatch.setattr(affairs_mod.tool._reminders, "_path", path)

    provider = FixedProvider(
        '[{"tool":"affairs.query","args":{"query":"我有什么要做的？"},'
        '"description":"查询真实个人事务"}]'
    )
    scheduler = TaskScheduler(provider=provider)
    task_id = scheduler.submit("我有什么要做的？", conversation_id="restart-session")
    for _ in range(40):
        scheduler.poll()
        task = scheduler._find_task(task_id)
        if task.status.is_terminal:
            break

    assert task.status == TaskStatus.SUCCEEDED
    assert "整理电脑桌面" in task.final_response
    assert "你还有1件未完成的事" in task.final_response


def test_affairs_finish_message_keeps_newest_items_and_user_facing_text(tmp_path):
    path = str(tmp_path / "reminders.json")
    store = Reminder(store_path=path)
    for index in range(6):
        store.set_reminder(f"旧事项{index}", when_text="5分钟后", due_at=2000.0 + index)
    store.set_reminder("整理书桌", when_text="10分钟后", due_at=3000.0)

    result = AffairsQuery(reminder_path=path).query("我有什么要做的？")
    from brain.executor import ExecutorResult
    from brain.planner import Step, StepStatus

    step = Step(tool="affairs.query", args={}, description="查询待办事务")
    step.status = StepStatus.SUCCESS
    step.result = ExecutorResult(success=True, data=result)
    reply = Planner(llm_provider=FixedProvider("")).finish_message([step])

    assert "整理书桌" in reply
    assert "旧事项0" in reply
    assert "查询待办事务（" not in reply
    assert len(reply) > 100
