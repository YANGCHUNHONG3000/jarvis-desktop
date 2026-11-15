"""
tools/windows.py — Windows 系统工具

功能：
  - open_app: 启动 Windows 应用程序（notepad, calc, cmd 等）
  - close_app: 强制关闭 Windows 应用程序（通过 taskkill）

平台限制：仅 Windows 系统可用。
"""
import subprocess
import platform

from tools import Tool, ToolExecutionError


class Windows:
    name = "windows"
    description = "Windows 系统工具：打开或关闭应用程序。输入 app_name（应用名称）。"

    @staticmethod
    def _check_platform() -> str | None:
        """检查当前平台是否为 Windows，非 Windows 返回错误信息"""
        if platform.system() != "Windows":
            return "unsupported platform: 此工具仅支持 Windows 系统"
        return None

    def execute(self, action: str = "", app_name: str = "") -> str:
        """
        执行 Windows 应用操作。

        Args:
            action: 操作类型，"open" 或 "close"
            app_name: 应用程序名称（不含 .exe 后缀）

        Returns:
            操作结果描述字符串
        """
        try:
            err = self._check_platform()
            if err:
                raise ToolExecutionError(err)

            if not action or not app_name:
                raise ToolExecutionError("请提供 action（open/close）和 app_name 参数")

            if action == "open":
                # 使用 start 命令启动应用（shell=True 确保调用 cmd）
                result = subprocess.run(["start", app_name], shell=True, check=False)
                if result.returncode != 0:
                    raise ToolExecutionError(
                        f"启动 {app_name} 失败: exit code {result.returncode}"
                    )
                return f"已启动应用：{app_name}"

            elif action == "close":
                # 使用 taskkill 强制终止进程
                result = subprocess.run(
                    ["taskkill", "/f", "/im", f"{app_name}.exe"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.returncode == 0:
                    return f"已关闭应用：{app_name}"
                else:
                    # taskkill 可能返回 128（进程不存在），返回友好信息
                    stderr = result.stderr.strip()
                    raise ToolExecutionError(
                        f"关闭 {app_name} 失败: {stderr or '进程可能不存在'}"
                    )

            else:
                raise ToolExecutionError(f"不支持的 action: {action}，仅支持 open/close")

        except ToolExecutionError:
            raise
        except Exception as e:
            raise ToolExecutionError(f"Windows 操作失败: {e}") from e


# 模块底部实例，供 ToolRouter 注册
tool = Windows()
