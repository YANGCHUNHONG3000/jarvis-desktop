"""
tools/clipboard.py — 剪贴板操作 Tool

功能：
  - copy: 将文本复制到系统剪贴板
  - paste: 读取系统剪贴板内容
  - read: 同 paste()，别名

平台限制：Windows 专用，使用 clip 和 powershell Get-Clipboard 命令。
"""
import subprocess
import platform

from tools import Tool, ToolExecutionError


class Clipboard:
    name = "clipboard"
    description = "剪贴板工具：复制文本到剪贴板或读取剪贴板内容。输入 action（copy/paste/read）和 text（复制时）。"

    @staticmethod
    def _check_platform() -> str | None:
        """检查当前平台是否为 Windows"""
        if platform.system() != "Windows":
            return "unsupported platform: 此工具仅支持 Windows 系统"
        return None

    def execute(self, action: str = "", text: str = "") -> str:
        """
        执行剪贴板操作。

        Args:
            action: 操作类型，"copy" 或 "paste"/"read"
            text: 复制时的文本内容（仅 copy 时需要）

        Returns:
            copy 返回确认信息，paste/read 返回剪贴板内容
        """
        try:
            err = self._check_platform()
            if err:
                raise ToolExecutionError(err)

            if action == "copy":
                if not text:
                    raise ToolExecutionError("请提供要复制的 text 参数")
                # 使用 clip 命令写入剪贴板
                subprocess.run(["clip"], input=text.encode("utf-8"), check=True)
                return f"已复制到剪贴板（{len(text)} 字符）"

            elif action in ("paste", "read"):
                # 使用 PowerShell 的 Get-Clipboard 命令读取剪贴板
                result = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    content = result.stdout.strip()
                    if not content:
                        return "（剪贴板为空）"
                    return content
                else:
                    raise ToolExecutionError(f"读取剪贴板失败: {result.stderr.strip()}")

            else:
                raise ToolExecutionError(f"不支持的 action: {action}，仅支持 copy/paste/read")

        except ToolExecutionError:
            raise
        except Exception as e:
            raise ToolExecutionError(f"剪贴板操作失败: {e}") from e


# 模块底部实例，供 ToolRouter 注册
tool = Clipboard()
