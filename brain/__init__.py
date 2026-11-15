"""
brain/provider.py — LLM Provider 抽象接口

所有 LLM 后端（DeepSeek / OpenClaw / Claude / GPT）实现此 Protocol。
Brain Worker 永远只调 provider.chat_stream()，不碰具体 API。
"""
from typing import Iterator, Protocol


class LLMProvider(Protocol):
    """流式 LLM Provider 接口"""

    def chat_stream(self, conversation: list[dict], text: str) -> Iterator[str]:
        """
        流式对话。
        conversation: 当前对话历史（list[{"role":..., "content":...}]）
        text: 用户最新输入
        Yields: LLM 输出的 token/delta（非标点切句，交由 SentenceBuilder 处理）
        """
        ...

    def reset(self, system_prompt: str = ""):
        """
        （可选）重置内部状态。
        默认 pass，Provider 内部自行决定是否实现。
        """
        ...
