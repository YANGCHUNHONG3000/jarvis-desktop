"""
tools/adb.py — Android ADB (Android Debug Bridge) 工具

功能：
  - dial: 通过 ADB 拨打电话号码
  - screenshot: 通过 ADB 截取设备屏幕
  - shell: 执行任意 ADB shell 命令

前置检查：每次操作前检查 adb devices 是否有设备连接。
"""
import subprocess
import platform
import os
import tempfile

from tools import Tool, ToolExecutionError


class ADB:
    name = "adb"
    description = "Android ADB 工具：拨打电话、截屏、执行 ADB shell 命令。输入 action（dial/screenshot/shell）和参数。"

    @staticmethod
    def _check_device() -> str | None:
        """
        检查 ADB 设备连接状态。

        Returns:
            None 表示有设备，字符串表示错误信息
        """
        try:
            result = subprocess.run(
                ["adb", "devices"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode != 0:
                return "ADB 未安装或无法运行"

            # 解析 adb devices 输出，寻找已连接的设备
            lines = result.stdout.strip().splitlines()
            # 第一行是 "List of devices attached"，之后逐行 device/offline
            devices = []
            for line in lines[1:]:
                line = line.strip()
                if line and "\tdevice" in line:
                    devices.append(line.split("\t")[0])

            if not devices:
                return "未检测到已连接的 ADB 设备"

            return None

        except FileNotFoundError:
            return "ADB（adb）未找到，请确认已安装并添加到 PATH"
        except subprocess.TimeoutExpired:
            return "ADB 设备检测超时"
        except Exception as e:
            return f"ADB 设备检测失败: {e}"

    def execute(self, action: str = "", phone_number: str = "", command: str = "") -> str:
        """
        执行 ADB 操作。

        Args:
            action: 操作类型，"dial" / "screenshot" / "shell"
            phone_number: 电话号码（仅 dial 时需要）
            command: ADB shell 命令（仅 shell 时需要）

        Returns:
            操作结果描述字符串
        """
        try:
            # 前置检查 ADB 设备连接
            err = self._check_device()
            if err:
                raise ToolExecutionError(err)

            if not action:
                raise ToolExecutionError("请提供 action 参数（dial/screenshot/shell）")

            if action == "dial":
                return self._dial(phone_number)

            elif action == "screenshot":
                return self._screenshot()

            elif action == "shell":
                return self._shell(command)

            else:
                raise ToolExecutionError(
                    f"不支持的 action: {action}，仅支持 dial/screenshot/shell"
                )

        except ToolExecutionError:
            raise
        except Exception as e:
            raise ToolExecutionError(f"ADB 操作失败: {e}") from e

    def _dial(self, phone_number: str) -> str:
        """通过 ADB 的 CALL Intent 拨打电话。

        旧实现把占位符 ``XX`` 留在 production command 中，表达式在
        subprocess.run() 之前就 NameError，导致 dial 永远不可用，且 fallback
        根本到不了。这里直接使用原本就存在的标准 Intent 路径。
        """
        if not phone_number:
            raise ToolExecutionError("请提供 phone_number 参数")

        try:
            result = subprocess.run(
                [
                    "adb", "shell", "am", "start",
                    "-a", "android.intent.action.CALL",
                    "-d", f"tel:{phone_number}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if result.returncode == 0:
                return f"已拨打电话（通过 Intent）：{phone_number}"
            stderr = (result.stderr or result.stdout or "").strip()
            raise ToolExecutionError(
                f"拨号失败: {stderr or 'ADB Intent 返回非零退出码'}"
            )
        except ToolExecutionError:
            raise
        except subprocess.TimeoutExpired as e:
            raise ToolExecutionError("拨号操作超时") from e
        except Exception as e:
            raise ToolExecutionError(f"拨号失败: {e}") from e

    def _screenshot(self) -> str:
        """通过 ADB 截取设备屏幕并保存"""
        try:
            # 在临时目录保存截图
            temp_dir = tempfile.gettempdir()
            screenshot_path = os.path.join(temp_dir, "adb_screenshot.png")

            result = subprocess.run(
                ["adb", "exec-out", "screencap", "-p"],
                capture_output=True,
                timeout=15,
                check=False,
            )

            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                raise ToolExecutionError(f"截屏失败: {stderr or '未知错误'}")

            if not result.stdout:
                raise ToolExecutionError("截屏失败: 未收到图片数据")

            # 保存截图到本地
            with open(screenshot_path, "wb") as f:
                f.write(result.stdout)

            return f"截屏成功，已保存到：{screenshot_path}（{len(result.stdout)} 字节）"

        except ToolExecutionError:
            raise
        except subprocess.TimeoutExpired as e:
            raise ToolExecutionError("截屏操作超时") from e
        except Exception as e:
            raise ToolExecutionError(f"截屏失败: {e}") from e

    def _shell(self, command: str) -> str:
        """执行 ADB shell 命令"""
        if not command:
            raise ToolExecutionError("请提供 command 参数")

        try:
            result = subprocess.run(
                ["adb", "shell", command],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

            output_parts = []
            if result.stdout:
                output_parts.append(result.stdout.strip())
            if result.stderr:
                stderr = result.stderr.strip()
                if stderr:
                    output_parts.append(f"[stderr] {stderr}")

            if not output_parts:
                output_parts.append("（无输出）")

            if result.returncode != 0:
                raise ToolExecutionError(
                    f"ADB shell exit code {result.returncode}: " + "\n".join(output_parts)
                )

            return "\n".join(output_parts)

        except ToolExecutionError:
            raise
        except subprocess.TimeoutExpired as e:
            raise ToolExecutionError("ADB shell 命令执行超时（30 秒）") from e
        except Exception as e:
            raise ToolExecutionError(f"ADB shell 执行失败: {e}") from e


# 模块底部实例，供 ToolRouter 注册
tool = ADB()
