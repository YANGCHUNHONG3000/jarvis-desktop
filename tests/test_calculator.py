# -*- coding: utf-8 -*-
"""Milestone Calculator（第三个真实工具）— 单元测试。

GPT 验收：覆盖正常运算、优先级、负数、除零、超长输入、代码注入。
"""
import pytest

from tools.calculator import Calculator


class TestCalculatorNormal:
    def test_basic_arith(self):
        c = Calculator()
        assert c.evaluate("125 * 18") == "2250"
        assert c.evaluate("2 + 3 * 4") == "14"
        assert c.evaluate("7 / 2") == "3.5"
        assert c.evaluate("17 // 5") == "3"
        assert c.evaluate("17 % 5") == "2"
        assert c.evaluate("2 ** 10") == "1024"

    def test_precedence_and_parens(self):
        c = Calculator()
        assert c.evaluate("1 + 2 * 3") == "7"          # * 优先于 +
        assert c.evaluate("(1 + 2) * 3") == "9"        # 括号覆盖
        assert c.evaluate("2 * 3 + 4 * 5") == "26"
        assert c.evaluate("10 - 2 - 3") == "5"         # 左结合

    def test_negative(self):
        c = Calculator()
        assert c.evaluate("-5 + 3") == "-2"
        assert c.evaluate("2 * -3") == "-6"
        assert c.evaluate("-(2 + 3)") == "-5"

    def test_float_and_int_normalization(self):
        c = Calculator()
        assert c.evaluate("4.0 + 0.5") == "4.5"
        assert c.evaluate("8 / 4") == "2"               # 整数结果去 .0

    def test_execute_contract(self):
        c = Calculator()
        assert c.execute(expression="3 + 4") == "7"
        from tools import ToolExecutionError
        with pytest.raises(ToolExecutionError, match="expression"):
            c.execute()


class TestCalculatorFailClosed:
    def test_divide_by_zero(self):
        c = Calculator()
        assert str(c.evaluate("1 / 0")).startswith("err")
        assert str(c.evaluate("5 // 0")).startswith("err")
        assert str(c.evaluate("5 % 0")).startswith("err")

    def test_empty_and_whitespace(self):
        c = Calculator()
        assert "err" in c.evaluate("")
        assert "err" in c.evaluate("   ")

    def test_too_long(self):
        c = Calculator()
        assert "err" in c.evaluate("1" * 300)

    def test_code_injection_blocked(self):
        c = Calculator()
        # 函数调用 / 属性访问 / 变量 / 列表 / import
        for expr in ["__import__('os')", "os.system('ls')",
                     "open('/etc/passwd')", "[1,2,3]", "a + 1",
                     "2 ** 3 ** 4", "().__class__"]:
            assert str(c.evaluate(expr)).startswith("err"), f"not blocked: {expr}"

    def test_pow_guard(self):
        c = Calculator()
        assert "err" in c.evaluate("9 ** 99")         # 幂指数过大
        assert "err" in c.evaluate("2 ** 100000")

    def test_syntax_error(self):
        c = Calculator()
        assert "err" in c.evaluate("1 +")
        assert "err" in c.evaluate("(1 + 2")


class TestCalculatorPermissionAndRegistry:
    def test_registry_has_evaluate(self):
        from tools.registry import get_registry
        reg = get_registry()
        assert "calculator.evaluate" in reg._tools

    def test_permission_auto(self):
        from brain.permission import PermissionManager, PermissionLevel
        pm = PermissionManager()
        assert pm.check("calculator.evaluate", {"expression": "1+1"}) == PermissionLevel.AUTO

    def test_planner_required_args(self):
        from brain.planner import _REQUIRED_ARGS
        assert "calculator.evaluate" in _REQUIRED_ARGS
        assert _REQUIRED_ARGS["calculator.evaluate"] == ["expression"]
