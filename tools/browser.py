"""
tools/browser.py — 浏览器操作 Tool

功能：
  - open_url: 用默认浏览器打开 URL
  - google_search: 打开 Google 搜索页面

依赖：Python 内置 webbrowser 模块（跨平台，零依赖）
"""
import webbrowser
import urllib.parse

from tools import Tool, ToolExecutionError


class Browser:
    name = "browser"
    description = "浏览器工具：打开 URL 或执行 Google 搜索。输入 url（必填），或 query（Google 搜索关键词）。"

    def execute(self, url: str = "", query: str = "") -> str:
        """
        执行浏览器操作。

        Args:
            url: 要打开的完整 URL（可选）
            query: Google 搜索关键词（可选，与 url 二选一）

        Returns:
            操作结果描述字符串
        """
        try:
            if query:
                # 对搜索关键词进行 URL 编码，构造 Google 搜索链接
                encoded = urllib.parse.quote(query)
                target_url = f"https://www.google.com/search?q={encoded}"
                opened = webbrowser.open(target_url)
                if not opened:
                    raise ToolExecutionError("系统没有成功接管浏览器打开请求")
                return f"已打开 Google 搜索页面，搜索关键词：{query}"

            if url:
                # 如果 URL 前不带协议，自动补充 https://
                if not url.startswith(("http://", "https://")):
                    url = "https://" + url
                opened = webbrowser.open(url)
                if not opened:
                    raise ToolExecutionError("系统没有成功接管浏览器打开请求")
                return f"已打开 URL：{url}"

            raise ToolExecutionError("请提供 url 或 query 参数")

        except ToolExecutionError:
            raise
        except Exception as e:
            raise ToolExecutionError(f"浏览器操作失败: {e}") from e


# 模块底部实例，供 ToolRouter 注册
tool = Browser()
