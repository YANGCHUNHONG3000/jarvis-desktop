"""
tools/__init__.py — Tool Framework

所有 Tool 实现此 Protocol。Brain Worker 通过 ToolRouter 调用。
不修改 Runtime 架构，不依赖 Controller / Queue。
"""
from typing import Any, Protocol


class ToolExecutionError(RuntimeError):
    """Tool 已被正确路由，但执行/参数/环境导致本次调用失败。

    Tool 不应把失败伪装成普通字符串返回给 Executor；否则 ExecutorResult 会
    success=True，Planner 会把失败当成功。
    """


class Tool(Protocol):
    """协议：Jarvis Tool 接口"""

    name: str
    description: str

    def execute(self, **kwargs) -> Any:
        """执行 Tool，返回结果字符串（供 LLM 消费）。"""
        ...


class ToolRouter:
    """Tool 路由 — 根据名称查找并调用"""

    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool):
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def list_tools(self) -> list[dict]:
        """LLM Tool Calling 格式的 tool 列表"""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                },
            }
            for t in self._tools.values()
        ]

    def call(self, name: str, **kwargs) -> str:
        """调用已注册 Tool。

        Router 只负责路由，不把异常包装成普通成功字符串。异常必须向 Executor
        传播，由 ExecutorResult.success=False 表达失败；否则 Planner 会把
        ``"Error executing ..."`` 当作成功结果继续执行。
        """
        tool = self._tools.get(name)
        if tool is None:
            raise KeyError(f"tool '{name}' not found")
        result = tool.execute(**kwargs)
        return str(result)
