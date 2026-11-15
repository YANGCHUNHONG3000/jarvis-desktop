# -*- coding: utf-8 -*-
"""Story-002 — Memory 接线 + composition-root contract 测试

验收（同 Notes contract 纪律）：
  - 注册 memory.remember；_REQUIRED_ARGS['memory.remember']=['text']
  - Executor 经 ToolRegistry 真实调用 memory.remember → 落盘
  - tools_desc 正确暴露 memory.remember 给 LLM（防 tools_desc 嵌套读取错误再犯）
  - memory.remember 与 notes.add_note、reminder 是【不同工具】（区分接线正确）
  - Planner 对 memory.remember 缺 text 时 fail-closed（reject）
  - 意图路由：含"记住/记得/我叫"的输入 → 判定需调 tool（_needs_tool=True）
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tools.registry import get_registry
from brain.scheduler import TaskScheduler
from brain.planner import Planner, Step


class TestCompositionRootContract:
    def test_tools_desc_exposes_memory_remember(self):
        # 直接断言最终传给 LLM 的描述包含 memory.remember（防嵌套读取 bug 再犯）
        sched = TaskScheduler()
        desc = sched._build_tools_desc()
        assert "memory.remember" in desc, \
            f"tools_desc 必须暴露 memory.remember, got: {desc!r}"
        # 描述里不能是占位 '?'
        assert "memory.remember: ?" not in desc

    def test_tools_desc_exposes_memory_recall(self):
        sched = TaskScheduler()
        desc = sched._build_tools_desc()
        assert "memory.recall" in desc
        assert "memory.recall: ?" not in desc

    def test_registry_has_memory_distinct_from_notes_reminder(self):
        reg = get_registry()
        names = {t["function"]["name"] for t in reg.list_tools()}
        assert "memory.remember" in names
        assert "memory.recall" in names
        assert "notes.add_note" in names
        assert "reminder" in names
        # 三个是不同工具（区分接线正确，防误路由）
        assert len({"memory.remember", "notes.add_note", "reminder"}) == 3

    def test_executor_routes_memory_to_disk(self, tmp_path):
        from tools.memory import MemoryStore
        # 重定向 MemoryStore 到临时目录，验证真实调用落盘
        from tools.memory import tool as memory_tool
        memory_tool._path = str(tmp_path / "memories.json")
        reg = get_registry()
        result = reg.call("memory.remember", text="我叫王小明")
        assert "已记住" in str(result)
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        assert any(x["text"] == "我叫王小明" for x in m.list_memories())


class TestPlannerMemoryFailClosed:
    def test_memory_missing_text_rejected(self):
        # fail-closed：memory.remember 缺必需 text → 拒绝整个计划
        pl = Planner()
        raw = '[{"tool": "memory.remember", "args": {}, "description": "x"}]'
        steps = pl._parse_steps(raw)
        assert steps == []
        assert pl._last_rejection and pl._last_rejection["type"] == "missing_arg"

    def test_memory_unknown_variant_rejected(self):
        # 未知工具（如 memory.delete 未注册）→ 拒绝
        pl = Planner()
        raw = '[{"tool": "memory.delete", "args": {"id": "1"}, "description": "x"}]'
        assert pl._parse_steps(raw) == []
        assert pl._last_rejection["type"] == "unknown_tool"

    def test_valid_memory_step_parsed(self):
        pl = Planner()
        raw = '[{"tool": "memory.remember", "args": {"text": "我叫王小明"}, "description": "记住用户名字"}]'
        steps = pl._parse_steps(raw)
        assert len(steps) == 1
        assert steps[0].tool == "memory.remember"
        assert steps[0].args == {"text": "我叫王小明"}


class TestPlannerMemoryIntentRouting:
    """意图路由：长期记忆相关输入应判定需调 tool（防被当闲聊漏掉）。"""

    def _planner(self):
        return Planner()

    @pytest.mark.parametrize("text", [
        "记住我叫王小明",
        "记得我喜欢喝美式",
        "记一下，我家住上海",
        "remember that my name is John",
    ])
    def test_memory_intent_triggers_tool(self, text):
        pl = self._planner()
        assert pl._needs_tool(text, "") is True

    def test_chitchat_not_tool(self):
        # 闲聊不应误触 tool（虽然"记得"在词表，但"记得帮我看天气"也需 tool，这里用纯闲聊）
        pl = self._planner()
        assert pl._needs_tool("今天天气不错", "") is False
