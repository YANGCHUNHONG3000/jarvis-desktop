"""
brain/executor.py — § Executor

职责：执行单步 Tool 调用，不做决策。
流程：Planner.Step → Permission.check() → ToolRegistry.call() → result → Planner.observe()

Executor 不关心"下一步做什么"。那是 Planner 的事。
"""
from brain.planner import Step, StepStatus
from brain.permission import PermissionManager, PermissionLevel
from tools.registry import get_registry


class ExecutorResult:
    """执行结果"""
    def __init__(self, success: bool, data: str, error: str = "",
                 blocked: bool = False, needs_confirm: bool = False):
        self.success = success
        self.data = data
        self.error = error
        self.blocked = blocked
        self.needs_confirm = needs_confirm

    def __str__(self):
        if self.blocked:
            return "[已阻止] 操作被安全策略禁止：" + self.error
        if not self.success:
            return "[失败] " + self.error
        return self.data


class Executor:
    """
    执行器 — 负责实际调用 Tool。
    不修改 Tool 内部逻辑，只做检查和转发的中间层。
    """

    def __init__(self, permission_manager: PermissionManager | None = None):
        self._permission = permission_manager or PermissionManager()

    @property
    def permission(self) -> PermissionManager:
        return self._permission

    @staticmethod
    def _call_args(step: Step) -> dict:
        """构造真正交给 Tool 的参数。

        source_task_id 是 Runtime 执行上下文，不允许由 LLM 覆盖。只注入明确
        支持幂等键的持久化工具，避免把内部参数泄漏给其它 Tool。
        """
        args = dict(step.args)
        if step.tool in {"notes.add_note", "memory.remember", "skills.run"}:
            source_task_id = getattr(step, "source_task_id", "")
            if source_task_id:
                args["source_task_id"] = source_task_id
        return args

    def run(self, step: Step) -> ExecutorResult:
        """
        执行单个步骤。

        流程：
          1. Permission 检查 → 返回 AUTO/CONFIRM/BLOCK
          2. 如果是 BLOCK → 返回 blocked
          3. 如果是 CONFIRM → 返回 needs_confirm（外部处理）
          4. 如果是 AUTO → 执行 Tool → 返回结果

        Args:
            step: 要执行的步骤

        Returns:
            ExecutorResult
        """
        # 1. 权限检查
        level = self._permission.check(step.tool, step.args)

        if level == PermissionLevel.BLOCK:
            step.status = StepStatus.FAILED
            desc = self._permission.describe(step.tool, step.args)
            return ExecutorResult(
                success=False,
                data="",
                error="操作被安全策略禁止：" + desc,
                blocked=True,
            )

        if level == PermissionLevel.CONFIRM:
            return ExecutorResult(
                success=False,
                data="",
                error=self._permission.describe(step.tool, step.args),
                needs_confirm=True,
            )

        # 2. 自动执行
        try:
            registry = get_registry()
            result = registry.call(step.tool, **self._call_args(step))
            return ExecutorResult(success=True, data=result)
        except Exception as e:
            step.status = StepStatus.FAILED
            return ExecutorResult(success=False, data="", error=str(e))

    def run_with_confirm(self, step: Step, confirmed: bool = True) -> ExecutorResult:
        """
        用户确认后执行（外部已收集确认）。

        Args:
            step: 要执行的步骤
            confirmed: 用户是否确认

        Returns:
            ExecutorResult
        """
        if not confirmed:
            step.status = StepStatus.SKIPPED
            return ExecutorResult(success=False, data="", error="用户取消")

        try:
            registry = get_registry()
            result = registry.call(step.tool, **self._call_args(step))
            return ExecutorResult(success=True, data=result)
        except Exception as e:
            step.status = StepStatus.FAILED
            return ExecutorResult(success=False, data="", error=str(e))
