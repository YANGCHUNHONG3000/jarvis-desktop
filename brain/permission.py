"""
brain/permission.py — § Permission Manager

安全策略表。在 Executor 执行 Tool 前检查是否需要用户确认。
危险操作：文件删除、PowerShell 破坏性命令、ADB shell 等。

用户确认通过 TTS 询问 + ASR 等待实现。Permission 只做策略定义和判断。
"""
from dataclasses import dataclass, field
from enum import Enum


class PermissionLevel(Enum):
    """权限等级"""
    AUTO = "auto"                    # 自动执行，无需确认
    CONFIRM = "confirm"              # 需用户口头确认
    BLOCK = "block"                  # 永久禁止执行


@dataclass
class ToolPermission:
    """单个 Tool 的权限策略"""
    level: PermissionLevel = PermissionLevel.AUTO
    always_confirm_commands: list[str] = field(default_factory=list)  # 匹配到这些参数时升级为 CONFIRM
    blocked_commands: list[str] = field(default_factory=list)         # 匹配到这些参数时 BLOCK
    blocked_keywords: list[str] = field(default_factory=list)         # 参数内容含这些关键词时 BLOCK
    max_args_len: int = 0  # 0 = 不限制


# ── 默认安全策略 ──
# 白名单模式：默认 AUTO，仅明确列出的危险操作需确认
_DEFAULT_POLICY: dict[str, ToolPermission] = {
    # 安全 Tool — 自动执行
    "calculator.evaluate": ToolPermission(),  # 纯数学计算（无需确认直接执行，GPT）
    "memory.remember": ToolPermission(),  # 长期记忆（本地低风险写，无需确认，Story-002）
    "memory.recall": ToolPermission(),  # 长期记忆只读检索（本地低风险）
    "affairs.query": ToolPermission(),  # 个人事务统一只读视图
    "skills.list": ToolPermission(),  # 技能目录只读
    # 复合工作流只确认一次；SkillRunner 仍会逐步执行 BLOCK 检查。
    "skills.run": ToolPermission(level=PermissionLevel.CONFIRM),
    "weather": ToolPermission(),         # 只读查询
    "browser": ToolPermission(),         # 只打开浏览器

    # 文件系统 — 默认 AUTO，仅特定操作需确认
    "filesystem": ToolPermission(
        level=PermissionLevel.AUTO,
        always_confirm_commands=["delete", "rm", "remove"],
        blocked_commands=[],
        blocked_keywords=["system32", "windows", "program files"],
    ),

    # Windows 应用 — 只允许启动已知安全应用
    "windows": ToolPermission(
        level=PermissionLevel.AUTO,
        # Windows.execute() 的真实 action 是 "close"，不是旧文档里的 close_app。
        always_confirm_commands=["close"],
        blocked_commands=[],
        blocked_keywords=["shutdown", "restart", "logoff"],
    ),

    # 剪贴板 — 读取需确认（含密码/敏感信息）
    "clipboard": ToolPermission(
        level=PermissionLevel.AUTO,
        always_confirm_commands=["paste", "read"],
    ),

    # PowerShell — 默认需确认
    "powershell": ToolPermission(
        level=PermissionLevel.CONFIRM,
        blocked_commands=[],
        blocked_keywords=[
            "rm ", "del ", "Remove-Item",
            "Format-", "Clear-",
            "shutdown", "restart-computer",
            "net user", "net localgroup",
            "reg ", "regedit",
        ],
    ),

    # ADB — 默认需确认
    "adb": ToolPermission(
        level=PermissionLevel.CONFIRM,
        always_confirm_commands=["dial"],
        blocked_commands=[],
        blocked_keywords=[
            "rm ", "reboot", "format",
            "install ", "uninstall",
        ],
    ),
}


class PermissionManager:
    """
    权限管理器。
    检查每次 Tool 调用是否允许执行。
    """

    def __init__(self, policy: dict[str, ToolPermission] | None = None):
        self._policy = policy or _DEFAULT_POLICY

    def check(self, tool_name: str, args: dict) -> PermissionLevel:
        """
        检查某次 Tool 调用的权限。

        Returns:
            PermissionLevel.AUTO — 可自动执行
            PermissionLevel.CONFIRM — 需要用户确认
            PermissionLevel.BLOCK — 禁止执行
        """
        perm = self._policy.get(tool_name)
        if perm is None:
            # 未注册的 Tool 默认需确认
            return PermissionLevel.CONFIRM

        # 检查 blocked 参数
        if self._is_blocked(perm, args):
            return PermissionLevel.BLOCK

        # 检查 always_confirm 条件
        if perm.level == PermissionLevel.CONFIRM:
            return PermissionLevel.CONFIRM

        if self._needs_confirm(perm, args):
            return PermissionLevel.CONFIRM

        return PermissionLevel.AUTO

    def _is_blocked(self, perm: ToolPermission, args: dict) -> bool:
        """检查参数是否触发 BLOCK"""
        for keyword in perm.blocked_keywords:
            for val in args.values():
                if isinstance(val, str) and keyword.lower() in val.lower():
                    return True
        return False

    def _needs_confirm(self, perm: ToolPermission, args: dict) -> bool:
        """检查参数是否触发 CONFIRM 升级"""
        for cmd in perm.always_confirm_commands:
            for key, val in args.items():
                if isinstance(val, str) and cmd.lower() in val.lower():
                    return True
        return False

    def describe(self, tool_name: str, args: dict) -> str:
        """生成用户确认消息描述"""
        descs = {
            "powershell": lambda a: "执行命令: %s" % a.get("command", "?"),
            "adb": lambda a: a.get("action", "?") + ": " + str(a),
            "filesystem": lambda a: a.get("action", "?") + " " + a.get("path", ""),
            "clipboard": lambda a: "读取剪贴板",
            "windows": lambda a: a.get("action", "?") + " " + a.get("app_name", ""),
            "skills.run": lambda a: (
                "运行技能 %s：事项“%s”，时间“%s”" % (
                    a.get("skill_name", "?"), a.get("text", "?"), a.get("when", "?")
                )
            ),
        }
        describe_fn = descs.get(tool_name, lambda a: "%s(%s)" % (tool_name, a))
        return describe_fn(args)

    def summary(self) -> str:
        """打印当前策略摘要"""
        lines = []
        for name, perm in sorted(self._policy.items()):
            level = perm.level.value
            extra = ""
            if perm.always_confirm_commands:
                extra += " confirm:" + ",".join(perm.always_confirm_commands)
            if perm.blocked_keywords:
                extra += " block:" + ",".join(perm.blocked_keywords[:3])
            lines.append("  %s: %s%s" % (name, level, extra))
        return "\n".join(lines)
