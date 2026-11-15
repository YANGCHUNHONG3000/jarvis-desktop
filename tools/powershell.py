"""
tools/powershell.py — PowerShell 命令执行 Tool

功能：
  - run: 执行 PowerShell 命令，返回 stdout 输出

安全限制：
  - 拒绝删除类命令（rm, del, Remove-Item, rmdir, rd 等）
  - 拒绝格式化类命令（Format-*, Clear-*）
  - 拒绝系统修改类命令（shutdown, restart-computer, stop-computer）
  - 超时 30 秒
"""
import subprocess
import time

from tools import Tool, ToolExecutionError


class PowerShell:
    name = "powershell"
    description = "PowerShell 命令执行工具。输入 command（要执行的 PowerShell 命令）。注意：删除/格式化等破坏性命令被禁止。"

    # 禁止的命令关键字（不区分大小写）
    _BLOCKED_PATTERNS: list[str] = [
        # 删除命令
        "rm ", "rm ", "rm -", "rm /", "rmdir", "rd ",
        "del ", "del ", "del -", "del /",
        "remove-item", "remove -item",
        "wipe ", "erase ",
        # 格式化命令
        "format-", "format ", "format:",
        "clear-", "clear ",
        # 系统操作
        "shutdown", "restart-computer", "stop-computer",
        "disable-", "enable-",
        # 权限/注册表修改
        "reg delete", "reg add", "reg import",
        "takeown", "icacls", "attrib ",
        # 网络危险操作
        "netsh ", "route ",
    ]

    @staticmethod
    def _is_safe(command: str) -> str | None:
        """
        检查命令是否安全。

        Returns:
            None 表示安全，字符串表示拒绝原因
        """
        cmd_lower = command.lower().strip()

        # 检查禁止模式
        for pattern in PowerShell._BLOCKED_PATTERNS:
            if pattern in cmd_lower:
                return f"安全限制：命令包含禁止的操作 [{pattern.strip()}]"

        return None

    def execute(self, command: str = "") -> str:
        """
        执行 PowerShell 命令。

        Args:
            command: 要执行的 PowerShell 命令

        Returns:
            命令的 stdout 输出，出错则返回错误信息
        """
        try:
            if not command:
                raise ToolExecutionError("请提供 command 参数")

            # 安全检查
            reason = self._is_safe(command)
            if reason:
                raise ToolExecutionError(reason)

            # 执行命令，超时 30 秒
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", command],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

            output_parts = []

            # stdout
            if result.stdout:
                output_parts.append(result.stdout.strip())
            else:
                output_parts.append("（无输出）")

            # stderr（但非致命错误）
            if result.stderr:
                stderr = result.stderr.strip()
                if stderr and "||" not in stderr:
                    output_parts.append(f"[stderr] {stderr}")

            # 非零退出码是真执行失败，不能作为 success=True 的普通文本返回。
            if result.returncode != 0:
                detail = "\n".join(output_parts)
                raise ToolExecutionError(
                    f"PowerShell exit code {result.returncode}: {detail}"
                )

            return "\n".join(output_parts)

        except ToolExecutionError:
            raise
        except subprocess.TimeoutExpired as e:
            raise ToolExecutionError("命令执行超时（30 秒）") from e
        except Exception as e:
            raise ToolExecutionError(f"PowerShell 执行失败: {e}") from e


# 模块底部实例，供 ToolRouter 注册
tool = PowerShell()
