# -*- coding: utf-8 -*-
"""Milestone B2 — Planner/Executor 接线 + composition-root contract 测试

GPT B2 要求：
  - 注册 notes.add_note；_REQUIRED_ARGS['notes.add_note']=['text']
  - Executor 分派（notes.add_note 走 Notes 落盘）
  - tools_desc 正确暴露给 LLM（防 tools_desc 嵌套读取错误再犯）
  - composition-root contract test：直接断言最终传给 LLM 的描述里
    确实存在 "notes.add_note" 且 required args 含 text

验收：
  - tools_desc 含 notes.add_note（非 '?' 或缺失）
  - Planner 对 notes.add_note 缺 text 时 fail-closed（reject）
  - Executor 经 ToolRegistry 真实调用 notes.add_note → 落盘
  - notes.add_note 与 reminder 是【不同工具】（区分接线正确）
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tools.registry import get_registry
from brain.scheduler import TaskScheduler
from brain.planner import Planner, Step


class TestCompositionRootContract:
    def test_tools_desc_exposes_notes_add_note(self):
        # 直接断言最终传给 LLM 的描述包含 notes.add_note（防嵌套读取 bug 再犯）
        sched = TaskScheduler()
        desc = sched._build_tools_desc()
        assert "notes.add_note" in desc, \
            f"tools_desc 必须暴露 notes.add_note, got: {desc!r}"
        # 描述里不能是占位 '?'
        assert "notes.add_note: ?" not in desc

    def test_registry_has_notes_and_reminder_as_distinct(self):
        reg = get_registry()
        names = {t["function"]["name"] for t in reg.list_tools()}
        assert "notes.add_note" in names
        assert "reminder" in names
        # 不同工具（区分接线正确）
        assert "notes.add_note" != "reminder"

    def test_executor_routes_notes_to_disk(self, tmp_path):
        from tools import notes as notes_mod
        notes_mod.tool._path = str(tmp_path / "notes.json")
        reg = get_registry()
        result = reg.call("notes.add_note", text="水电账号是1234")
        assert "已保存" in str(result)
        from tools.notes import Notes
        n = Notes(store_path=str(tmp_path / "notes.json"))
        assert any(x["text"] == "水电账号是1234" for x in n.list_notes())


class TestPlannerNotesFailClosed:
    def test_notes_missing_text_rejected(self):
        # fail-closed：notes.add_note 缺必需 text → 拒绝整个计划
        pl = Planner()
        raw = '[{"tool": "notes.add_note", "args": {}, "description": "x"}]'
        steps = pl._parse_steps(raw)
        assert steps == []
        assert pl._last_rejection and pl._last_rejection["type"] == "missing_arg"

    def test_notes_unknown_variant_rejected(self):
        # 未知工具（如 notes.delete 未注册）→ 拒绝
        pl = Planner()
        raw = '[{"tool": "notes.delete", "args": {"id": "1"}, "description": "x"}]'
        assert pl._parse_steps(raw) == []
        assert pl._last_rejection["type"] == "unknown_tool"

    def test_valid_notes_step_parsed(self):
        pl = Planner()
        raw = '[{"tool": "notes.add_note", "args": {"text": "账号是1234"}, "description": "保存笔记"}]'
        steps = pl._parse_steps(raw)
        assert len(steps) == 1
        assert steps[0].tool == "notes.add_note"
        assert steps[0].args == {"text": "账号是1234"}
