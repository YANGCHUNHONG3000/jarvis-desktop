"""
tools/calculator.py — 计算器 Tool（第三个真实工具，GPT 定顺序）

注册名：calculator.evaluate（Planner 发射名 = _REQUIRED_ARGS['calculator.evaluate']）。
子命令语义：evaluate(expression) 求一个数学表达式。GPT 要求"无需确认直接执行",
permission 策略层为 AUTO（纯数学，低风险，无副作用）。

安全约束（fail-closed，GPT 验收硬指标）：
  - 禁用 Python eval；只做 AST 白名单遍历。
  - 只允许：数字常量、括号（隐式）、一元负号，二元 + - * / // % **。
  - 函数调用、变量名、切片、属性访问、列表等一律拒绝（AST 遇到未白名单节点 → 抛错）。
  - 限制：表达式长度 ≤ 200 字符；指数运算结果/底数/幂受保护（防超大数 DoS）；
    最终结果绝对值 ≤ 1e15（超出报错，不返回 inf/超大）。
  - 除零 → 明确错误；非法字符/空输入 → fail-closed。
"""
import ast
import math
import operator

from tools import Tool, ToolExecutionError

# 白名单：允许的 AST 二元/一元运算符 → Python 实现
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,   # //
    ast.Mod: operator.mod,             # %
    ast.Pow: operator.pow,             # **
}
_UNARY_OPS = {
    ast.USub: operator.neg,            # 一元负号
    ast.UAdd: operator.pos,            # 一元正号
}

_MAX_LEN = 200          # 表达式最大字符数
_MAX_RESULT = 1e15      # 结果绝对值上限
_MAX_POW_RESULT = 1e9   # 指数运算：防止超大中间结果（如 9**9**9）
_MAX_POW_EXPONENT = 50  # 指数运算：幂上限（防 2**1000000）


class Calculator:
    name = "calculator.evaluate"   # 注册名 = Planner 发射名（GPT）
    description = (
        "计算数学表达式。evaluate(expression)：求值纯数学表达式，"
        "支持数字与 + - * / // % **（以及括号、负数）。例如 evaluate(expression=\"125 * 18\")。"
        "只做数学运算，不执行任何代码。"
    )

    def evaluate(self, expression: str) -> str:
        """求值并返回文本结果（fail-closed）。"""
        if not isinstance(expression, str):
            return "err: expression 必须是字符串"
        expr = expression.strip()
        if not expr:
            return "err: 表达式为空"
        if len(expr) > _MAX_LEN:
            return f"err: 表达式过长（>{_MAX_LEN} 字符）"
        try:
            tree = ast.parse(expr, mode="eval")
            value = self._eval_node(tree.body, depth=0)
        except ZeroDivisionError:
            return "err: 除零错误"
        except (ValueError, ArithmeticError) as e:
            return f"err: {e}"
        except SyntaxError:
            return "err: 表达式语法错误"
        except Exception as e:
            # 任何未预期（含未白名单节点）→ fail-closed，不透露内部细节过多
            return f"err: 不支持的表达式（{type(e).__name__}）"

        # 结果校验
        try:
            if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                return "err: 结果非法（NaN/Inf）"
            if abs(value) > _MAX_RESULT:
                return f"err: 结果过大（>1e15）"
        except TypeError:
            return "err: 结果类型非法"

        # 整数则去掉 .0
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value)

    def _eval_node(self, node, depth: int) -> float:
        if depth > 60:   # 深度防护（嵌套括号 DoS）
            raise ValueError("表达式嵌套过深")
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise ValueError("只允许数字常量")
        if isinstance(node, ast.BinOp):
            op = _BIN_OPS.get(type(node.op))
            if op is None:
                raise ValueError(f"不支持的运算符: {type(node.op).__name__}")
            left = self._eval_node(node.left, depth + 1)
            right = self._eval_node(node.right, depth + 1)
            if isinstance(node.op, ast.Pow):
                # 幂保护
                if abs(left) > _MAX_POW_RESULT:
                    raise ValueError("底数过大")
                if abs(right) > _MAX_POW_EXPONENT:
                    raise ValueError("幂指数过大")
                val = op(left, right)
                if abs(val) > _MAX_POW_RESULT * _MAX_POW_RESULT:
                    raise ValueError("指数结果过大")
                return val
            return op(left, right)
        if isinstance(node, ast.UnaryOp):
            op = _UNARY_OPS.get(type(node.op))
            if op is None:
                raise ValueError(f"不支持的一元运算符: {type(node.op).__name__}")
            return op(self._eval_node(node.operand, depth + 1))
        # 其余节点（Call/Name/List/Attribute...）= 函数调用/变量/代码注入 → fail-closed
        raise ValueError("只允许纯数学表达式")

    def execute(self, **kwargs) -> str:
        """Tool 统一入口。evaluate(expression) 唯一对外开放。"""
        expression = kwargs.get("expression")
        if expression is None:
            raise ToolExecutionError("calculator 缺少 expression 参数")
        result = self.evaluate(expression)
        if result.startswith("err:"):
            raise ToolExecutionError(result[4:].strip())
        return result


tool = Calculator()
