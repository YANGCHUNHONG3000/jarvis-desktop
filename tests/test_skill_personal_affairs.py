# -*- coding: utf-8 -*-
"""Story-003: first reusable Skill workflow."""
import json
import re

from brain.scheduler import TaskScheduler, TaskStatus
from skills.runner import SkillRunner
from tools import ToolRouter
from tools.notes import Notes
from tools.memory import MemoryStore
from tools.reminder import Reminder


class SkillReplayProvider:
    def reset(self, system_prompt):
        pass

    def chat_stream(self, history, prompt):
        match = re.search(r"用户说：(.+)", prompt)
        text = match.group(1).strip() if match else ""
        if "有哪些技能" in text:
            yield '[{"tool":"skills.list","args":{},"description":"列出技能"}]'
        elif "记下来" in text and "提醒" in text:
            yield json.dumps([{
                "tool": "skills.run",
                "args": {
                    "skill_name": "personal_affairs",
                    "text": "交电费",
                    "when": "in 5 minutes",
                },
                "description": "保存事项并设置提醒",
            }], ensure_ascii=False)
        else:
            yield "NO_TOOLS"


def _drive(scheduler, task_id, confirm=None):
    for _ in range(80):
        scheduler.poll()
        task = scheduler._find_task(task_id)
        if task.status == TaskStatus.WAITING_CONFIRMATION and confirm is not None:
            scheduler.resolve_confirmation(task_id, allowed=confirm)
            confirm = None
        if task.status.is_terminal:
            return task
    return scheduler._find_task(task_id)


def _point_stores(tmp_path):
    from tools import notes as notes_mod, memory as memory_mod, reminder as reminder_mod
    note_path = str(tmp_path / "notes.json")
    memory_path = str(tmp_path / "memories.json")
    reminder_path = str(tmp_path / "reminders.json")
    notes_mod.tool._path = note_path
    memory_mod.tool._path = memory_path
    reminder_mod.tool._path = reminder_path
    notes_mod.tool._ensure_store()
    memory_mod.tool._ensure_store()
    reminder_mod.tool._ensure_store()
    return note_path, memory_path, reminder_path


def test_skill_registry_is_listable_and_exposed_as_tools():
    from skills.registry import get_skill_registry
    from tools.registry import get_registry

    installed = get_skill_registry().list_skills()
    assert [item["name"] for item in installed] == ["personal_affairs"]
    names = set(get_registry()._tools)
    assert {"skills.list", "skills.run"} <= names


def test_planner_rejects_incomplete_personal_affairs_input():
    from brain.planner import Planner
    planner = Planner()
    result = planner._parse_steps(
        '[{"tool":"skills.run","args":'
        '{"skill_name":"personal_affairs","text":"交电费"}}]'
    )
    assert result == []
    assert planner._last_rejection["type"] == "missing_arg"
    assert "when" in planner._last_rejection["detail"]


def test_confirmation_decline_writes_nothing(tmp_path):
    note_path, memory_path, reminder_path = _point_stores(tmp_path)
    scheduler = TaskScheduler(provider=SkillReplayProvider())
    task_id = scheduler.submit("把交电费记下来，五分钟后提醒我", conversation_id="s1")

    for _ in range(20):
        scheduler.poll()
        if scheduler._find_task(task_id).status == TaskStatus.WAITING_CONFIRMATION:
            break
    assert Notes(note_path).list_notes() == []
    assert MemoryStore(memory_path)._read() == []
    assert Reminder(reminder_path)._read() == []

    task = _drive(scheduler, task_id, confirm=False)
    assert task.status == TaskStatus.CANCELLED
    assert Notes(note_path).list_notes() == []
    assert MemoryStore(memory_path)._read() == []
    assert Reminder(reminder_path)._read() == []


def test_confirmed_skill_persists_both_and_is_idempotent(tmp_path):
    note_path, memory_path, reminder_path = _point_stores(tmp_path)
    scheduler = TaskScheduler(provider=SkillReplayProvider())
    task_id = scheduler.submit("把交电费记下来，五分钟后提醒我", conversation_id="s2")
    task = _drive(scheduler, task_id, confirm=True)

    assert task.status == TaskStatus.SUCCEEDED, task.reason
    notes = Notes(note_path).list_notes()
    memories = MemoryStore(memory_path)._read()
    reminders = Reminder(reminder_path)._read()
    assert [item["text"] for item in notes] == ["交电费"]
    assert [item["text"] for item in memories] == ["交电费"]
    assert [item["text"] for item in reminders] == ["交电费"]
    assert reminders[0]["due_at"] is not None

    # Same runtime task identity retried: both child stores remain exactly-once.
    SkillRunner().run(
        "personal_affairs",
        {"text": "交电费", "when": "in 5 minutes"},
        source_task_id=task.task.task_id,
    )
    assert len(Notes(note_path).list_notes()) == 1
    assert len(MemoryStore(memory_path)._read()) == 1
    assert len(Reminder(reminder_path)._read()) == 1


def test_ambiguous_time_fails_before_any_write(tmp_path):
    note_path, memory_path, reminder_path = _point_stores(tmp_path)
    router = ToolRouter()
    router.register(Notes(note_path))
    router.register(Reminder(reminder_path))
    runner = SkillRunner(tool_registry=router)

    try:
        runner.run(
            "personal_affairs",
            {"text": "交电费", "when": "以后有空"},
            source_task_id="task-ambiguous",
        )
        raise AssertionError("ambiguous time should fail")
    except Exception as exc:
        assert "未保存笔记也未创建提醒" in str(exc)

    assert Notes(note_path).list_notes() == []
    assert MemoryStore(memory_path)._read() == []
    assert Reminder(reminder_path)._read() == []
