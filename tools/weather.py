"""
tools/weather.py — 天气查询 Tool（Demo 占位）

生产环境接入：https://wttr.in / OpenWeatherMap / 和风天气
"""
import urllib.request
import json

from tools import Tool, ToolExecutionError


class Weather:
    name = "weather"
    description = "查询城市当前天气。输入城市名（中文或英文）。"

    def execute(self, city: str) -> str:
        """Demo：通过 wttr.in 查询（无需 API Key）。"""
        city = (city or "").strip()
        if not city:
            raise ToolExecutionError("天气查询缺少 city")
        url = f"https://wttr.in/{urllib.request.quote(city)}?format=%C+%t+%w"
        try:
            resp = urllib.request.urlopen(url, timeout=5)
            text = resp.read().decode("utf-8").strip()
            if not text:
                raise ToolExecutionError(f"{city} 天气服务返回空响应")
            return text
        except ToolExecutionError:
            raise
        except Exception as e:
            raise ToolExecutionError(f"无法获取 {city} 的天气: {e}") from e


tool = Weather()
