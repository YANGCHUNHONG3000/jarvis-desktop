# -*- coding: utf-8 -*-
"""M17 长期记忆读取闭环：保存后的事实可由独立只读 Tool 检索。"""
import pytest

from brain.permission import PermissionLevel, PermissionManager
from brain.planner import Planner
from tools import ToolExecutionError
from tools.memory import MemoryStore
from tools.memory_recall import MemoryRecall


def test_recall_finds_relevant_chinese_fact(tmp_path):
    path = str(tmp_path / "memories.json")
    store = MemoryStore(store_path=path)
    store.remember("我叫王小明")
    store.remember("我喜欢喝美式咖啡")

    result = MemoryRecall(store_path=path).recall("你记得我叫什么吗")

    assert "我叫王小明" in result
    assert "我喜欢喝美式咖啡" not in result


def test_recall_finds_relevant_english_fact(tmp_path):
    path = str(tmp_path / "memories.json")
    store = MemoryStore(store_path=path)
    store.remember("my favorite drink is coffee")
    store.remember("my bank account ends in 1234")

    result = MemoryRecall(store_path=path).recall("what is my favorite drink")

    assert "my favorite drink is coffee" in result
    assert "1234" not in result


def test_recall_no_match_does_not_dump_unrelated_memory(tmp_path):
    path = str(tmp_path / "memories.json")
    MemoryStore(store_path=path).remember("我的银行卡尾号是 1234")

    result = MemoryRecall(store_path=path).recall("我喜欢什么电影")

    assert result == "未找到相关长期记忆。"
    assert "1234" not in result


def test_recall_requires_query(tmp_path):
    tool = MemoryRecall(store_path=str(tmp_path / "memories.json"))
    with pytest.raises(ToolExecutionError):
        tool.execute(query="")


def test_planner_and_permission_contract():
    planner = Planner()
    steps = planner._parse_steps(
        '[{"tool":"memory.recall","args":{"query":"我叫什么"},"description":"读取记忆"}]'
    )
    assert len(steps) == 1
    assert steps[0].tool == "memory.recall"
    assert planner._parse_steps(
        '[{"tool":"memory.recall","args":{},"description":"读取记忆"}]'
    ) == []
    assert planner._last_rejection["type"] == "missing_arg"
    assert PermissionManager().check("memory.recall", {"query": "我叫什么"}) \
        is PermissionLevel.AUTO


def test_recall_style_question_enters_tool_planner():
    planner = Planner()
    assert planner._needs_tool("我有什么关于整理桌面的事项吗？", "memory.recall")
