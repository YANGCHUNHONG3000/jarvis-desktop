# -*- coding: utf-8 -*-
"""Milestone B3 — 配对 Golden Path（GPT: 区分评测与闭环）

两条配对用例，通过完整 Scheduler（含确认）验证 note 与 reminder 区分闭环：
  ① "记下水电账号是1234" → notes.add_note → 重启精确读到 1234（不写 reminder）
  ② "明天9点提醒我交水电费" → reminder → 只写 reminders.json（不写 notes.json）

用 Replay Provider 按意图回放合法 JSON（离线，0 API）；走真实 Planner/
Executor/ToolRegistry/落盘；确认经 resolve_confirmation。
"""
import os
import sys
import json
import re
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from brain.scheduler import TaskScheduler, TaskStatus
from tools.notes import Notes
from tools.reminder import Reminder


class IntentReplayProvider:
    """按用户输入回放 note/reminder Step JSON（离线确定性路由）。"""
    def reset(self, system_prompt):
        pass

    def chat_stream(self, history, prompt):
        m = re.search(r"用户说：(.+)", prompt)
        txt = m.group(1).strip() if m else ""
        if "记下" in txt:
            yield json.dumps([{"tool": "notes.add_note", "args": {"text": txt},
                               "description": "保存笔记"}], ensure_ascii=False)
        elif "提醒我" in txt:
            yield json.dumps([{"tool": "reminder",
                               "args": {"text": txt, "when": "tomorrow 9am"},
                               "description": "设置提醒"}], ensure_ascii=False)
        else:
            yield "NO_TOOLS"


def _drive(sched, tid):
    for _ in range(60):
        sched.poll()
        st = sched._find_task(tid)
        if st and st.status == TaskStatus.WAITING_CONFIRMATION:
            sched.resolve_confirmation(tid, allowed=True)
        elif st and st.status.is_terminal:
            return st
    return sched._find_task(tid)


class TestNotesVsReminderGoldenPath:
    def test_note_persists_exact_readable_no_reminder(self, tmp_path):
        npath = str(tmp_path / "notes.json")
        rpath = str(tmp_path / "reminders.json")
        from tools import notes as notes_mod, reminder as reminder_mod
        notes_mod.tool._path = npath
        reminder_mod.tool._path = rpath

        sched = TaskScheduler(provider=IntentReplayProvider())
        tid = sched.submit("记下水电账号是1234", conversation_id="gp-note")
        st = _drive(sched, tid)
        assert st.status == TaskStatus.SUCCEEDED, st.reason

        # notes.json 精确读到 1234
        n = Notes(store_path=npath)
        assert any(x["text"] == "记下水电账号是1234" for x in n.list_notes())
        # reminders.json 不得有内容（不串库）
        assert Reminder(store_path=rpath)._read() == []

        # 重启：全新实例仍精确读
        n2 = Notes(store_path=npath)
        assert any(x["text"] == "记下水电账号是1234" for x in n2.list_notes())

    def test_reminder_writes_only_reminders(self, tmp_path):
        npath = str(tmp_path / "notes.json")
        rpath = str(tmp_path / "reminders.json")
        from tools import notes as notes_mod, reminder as reminder_mod
        notes_mod.tool._path = npath
        reminder_mod.tool._path = rpath

        sched = TaskScheduler(provider=IntentReplayProvider())
        tid = sched.submit("明天9点提醒我交水电费", conversation_id="gp-rem")
        st = _drive(sched, tid)
        assert st.status == TaskStatus.SUCCEEDED, st.reason

        assert len(Reminder(store_path=rpath)._read()) == 1   # reminder 落盘
        assert Notes(store_path=npath).list_notes() == []     # 不写 notes.json
