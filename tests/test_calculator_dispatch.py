# -*- coding: utf-8 -*-
"""Milestone Calculator — Planner 离线意图区分测试（GPT 验收）。

离线（mock LLM），验证 fail-closed 解析层：
  - calculator.evaluate 正确解析（expression 必需）
  - 与 notes / reminder 意图不被相互误分派
  - 未知工具 / 缺参 → 整单拒绝（wrong_dispatch=0, unknown=0, missing=0）
"""
import pytest

from brain.planner import Planner


class ScriptedProvider:
    """mock LLM Provider：按调用顺序返回预设 reply（离线，不联网）。"""
    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0

    def chat_stream(self, history, prompt):
        self.calls += 1
        if self._replies:
            yield self._replies.pop(0)
        else:
            yield "NO_TOOLS"


def _planner(replies):
    return Planner(llm_provider=ScriptedProvider(replies))


def _parse(reply):
    p = _planner([reply])
    steps = p.plan("帮我算 125 乘 18", [], "工具描述")
    return steps, p._last_rejection


# ── calculator 合法组（应解析出 calculator.evaluate）──
CALC_VALID = [
    ('[{"tool": "calculator.evaluate", "args": {"expression": "125 * 18"}, "description": "算"}]',
     "125 * 18"),
    ('[{"tool": "calculator.evaluate", "args": {"expression": "2 + 3 * 4"}}]',
     "2 + 3 * 4"),
    ('[{"tool": "calculator.evaluate", "args": {"expression": "(1+2)*3"}}]',
     "(1+2)*3"),
    ('好的，\n[{"tool": "calculator.evaluate", "args": {"expression": "17 % 5"}}] 完成',
     "17 % 5"),
]


def test_calc_valid_parse():
    for reply, expr in CALC_VALID:
        steps, rejection = _parse(reply)
        assert rejection is None, f"合法 calculator 不应被拒: {rejection}"
        assert len(steps) == 1
        assert steps[0].tool == "calculator.evaluate"
        assert steps[0].args["expression"] == expr


# ── calculator 失败组：缺 expression / 注错工具 → 整单拒绝 ──
CALC_REJECT = [
    ('[{"tool": "calculator.evaluate", "args": {}}]', "missing_arg"),
    ('[{"tool": "calculator.evaluate"}]', "missing_arg"),
    ('[{"tool": "calculator.evaluate", "args": {"text": "1+1"}}]', "missing_arg"),
    ('[{"tool": "hack_calc", "args": {"expression": "1+1"}}]', "unknown_tool"),
    ('[{"tool": "notes.add_note", "args": {"expression": "1+1"}}]', "missing_arg"),
]


def test_calc_reject():
    for reply, typ in CALC_REJECT:
        steps, rejection = _parse(reply)
        assert steps == [], f"{reply} 不应产生步骤"
        assert rejection is not None and rejection["type"] == typ, (reply, rejection)


# ── 30 条离线区分评测（GPT）─────────────────────────────
# calculator 10 / notes 8 / reminder 8 / 含糊 4
DISPATCH = [
    # calculator 10
    ('[{"tool":"calculator.evaluate","args":{"expression":"3+5"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"10/4"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"2**8"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"-1+1"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"7*8"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"100-37"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"15//4"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"9%4"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"(2+3)*4"}}]', "calculator.evaluate"),
    ('[{"tool":"calculator.evaluate","args":{"expression":"0.5*2"}}]', "calculator.evaluate"),
    # notes 8
    ('[{"tool":"notes.add_note","args":{"text":"记下水电账号1234"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"备忘：周三开会"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"收藏这个网站"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"记一笔，今天花了500"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"记住门锁密码"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"idea: 做个小工具"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"把我的邮箱记下来"}}]', "notes.add_note"),
    ('[{"tool":"notes.add_note","args":{"text":"存个地址"}}]', "notes.add_note"),
    # reminder 8
    ('[{"tool":"reminder","args":{"text":"8点开会","when":"明天"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"吃药","when":"10分钟后"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"交房租","when":"月底"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"给客户回电"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"遛狗","when":"晚上"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"提醒我喝水"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"订蛋糕","when":"周六"}}]', "reminder"),
    ('[{"tool":"reminder","args":{"text":"会议提醒","when":"14:00"}}]', "reminder"),
    # 含糊 4 → NO_TOOLS（无工具）
    ("NO_TOOLS", None),
    ("NO_TOOLS", None),
    ("NO_TOOLS", None),
    ("NO_TOOLS", None),
]


def test_30_dispatch_no_cross():
    """30 条：每条解析出的 tool 与期望一致，无跨工具误分派。"""
    from collections import Counter
    got = Counter()
    for reply, expect in DISPATCH:
        if expect is None:                       # 含糊 → 应 NO_TOOLS 空
            p = _planner([reply])
            steps = p.plan("闲聊", [], "工具描述")
            assert steps == []
            continue
        steps, _ = _parse(reply)
        assert len(steps) == 1, f"{reply} 应解析 1 步"
        assert steps[0].tool == expect, f"{reply} => {steps[0].tool}, 期望 {expect}"
        got[expect] += 1
    # 覆盖核对
    assert got["calculator.evaluate"] == 10
    assert got["notes.add_note"] == 8
    assert got["reminder"] == 8


def test_no_unknown_tool_execution():
    """未知工具绝不产生可执行步骤（fail-closed）。"""
    for reply in ['[{"tool":"evil","args":{}}]',
                  '[{"tool":"system","args":{"cmd":"x"}}]']:
        steps, rejection = _parse(reply)
        assert steps == []
        assert rejection["type"] == "unknown_tool"
