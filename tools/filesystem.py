"""
tools/filesystem.py — 文件系统操作 Tool

功能：
  - list_dir: 列出指定目录内容
  - read_file: 读取文本文件内容（最大 100KB）
  - write_file: 写入文本文件内容

安全限制：
  - 拒绝路径包含 ".." 的访问
  - 拒绝访问操作系统敏感目录（如 C:\\Windows）
  - 文件大小上限 100KB
"""
import os
import platform

from tools import Tool, ToolExecutionError


class Filesystem:
    name = "filesystem"
    description = "文件系统工具：列出目录、读取文件、写入文件。输入 action（list_dir/read_file/write_file）、path 路径。"

    # 禁止访问的系统目录列表（不区分大小写）
    _FORBIDDEN_DIRS: set[str] = set()

    @classmethod
    def _init_forbidden(cls):
        """初始化禁止访问的目录列表（需获取当前系统信息）"""
        if cls._FORBIDDEN_DIRS:
            return
        system = platform.system()
        if system == "Windows":
            # Windows 敏感系统目录
            cls._FORBIDDEN_DIRS = {
                os.environ.get("SystemRoot", "C:\\Windows").lower(),
                os.environ.get("WINDIR", "C:\\Windows").lower(),
                "c:\\windows",
                "c:\\windows\\system32",
                "c:\\windows\\system",
                "c:\\windows\\syswow64",
                "c:\\program files",
                "c:\\program files (x86)",
                "c:\\programdata",
                "c:\\recovery",
                "c:\\$recycle.bin",
                "c:\\system volume information",
            }
        else:
            # Unix 敏感系统目录
            cls._FORBIDDEN_DIRS = {
                "/etc",
                "/proc",
                "/sys",
                "/dev",
                "/boot",
                "/root",
                "/var/log",
                "/var/cache",
            }

    @staticmethod
    def _validate_path(path: str) -> str | None:
        """
        验证路径安全性。

        Returns:
            None 表示通过，字符串表示错误信息
        """
        # 禁止路径穿越
        if ".." in path.split(os.sep):
            return "安全限制：不允许访问上级目录（..）"

        # 获取绝对路径
        abs_path = os.path.abspath(path)
        abs_path_lower = abs_path.lower()

        # 检查是否在禁止的系统目录内
        Filesystem._init_forbidden()
        for forbidden in Filesystem._FORBIDDEN_DIRS:
            if abs_path_lower.startswith(forbidden):
                return f"安全限制：不允许访问系统目录 {forbidden}"

        return None

    def execute(self, action: str = "", path: str = "", content: str = "") -> str:
        """
        执行文件系统操作。

        Args:
            action: 操作类型，"list_dir" / "read_file" / "write_file"
            path: 目标路径
            content: 写入内容（仅 write_file 时需要）

        Returns:
            操作结果描述字符串
        """
        try:
            if not action:
                raise ToolExecutionError("请提供 action 参数（list_dir/read_file/write_file）")
            if not path:
                raise ToolExecutionError("请提供 path 参数")

            # 路径安全检查
            err = self._validate_path(path)
            if err:
                raise ToolExecutionError(err)

            if action == "list_dir":
                return self._list_dir(path)

            elif action == "read_file":
                return self._read_file(path)

            elif action == "write_file":
                return self._write_file(path, content)

            else:
                raise ToolExecutionError(
                    f"不支持的 action: {action}，仅支持 list_dir/read_file/write_file"
                )

        except ToolExecutionError:
            raise
        except PermissionError as e:
            raise ToolExecutionError(f"权限不足：无法访问 {path}") from e
        except FileNotFoundError as e:
            raise ToolExecutionError(f"路径不存在：{path}") from e
        except Exception as e:
            raise ToolExecutionError(f"文件系统操作失败: {e}") from e

    def _list_dir(self, path: str) -> str:
        """列出目录内容"""
        if not os.path.isdir(path):
            raise ToolExecutionError(f"路径不是目录：{path}")

        entries = os.listdir(path)
        if not entries:
            return f"目录 {path} 为空"

        # 构建目录列表（区分文件和目录）
        lines = [f"📁 {path} 的内容："]
        for entry in sorted(entries):
            full = os.path.join(path, entry)
            if os.path.isdir(full):
                lines.append(f"  📁 {entry}\\")
            else:
                # 显示文件大小
                size = os.path.getsize(full)
                lines.append(f"  📄 {entry}  ({self._format_size(size)})")

        return "\n".join(lines)

    def _read_file(self, path: str) -> str:
        """读取文本文件内容（最大 100KB）"""
        if not os.path.isfile(path):
            raise ToolExecutionError(f"文件不存在：{path}")

        size = os.path.getsize(path)
        if size > 100 * 1024:
            raise ToolExecutionError(
                f"文件过大（{self._format_size(size)}），仅支持读取 100KB 以内的文件"
            )

        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return content

    def _write_file(self, path: str, content: str) -> str:
        """写入文本文件"""
        # 确保父目录存在
        parent = os.path.dirname(path)
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)

        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"已写入 {len(content)} 字符到 {path}"

    @staticmethod
    def _format_size(size: int) -> str:
        """将字节数转为可读格式"""
        if size < 1024:
            return f"{size} B"
        elif size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        else:
            return f"{size / 1024 / 1024:.1f} MB"


# 模块底部实例，供 ToolRouter 注册
tool = Filesystem()
