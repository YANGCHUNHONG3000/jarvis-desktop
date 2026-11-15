"""
brain/memory.py — 对话记忆接口 + 滑动窗口实现

设计原则：
- 不修改 Runtime 架构
- Brain Worker 通过此接口管理对话历史
- 滑动窗口：保留最近 N 轮对话
- 超 token 窗口时：自动摘要旧内容
"""
from typing import Optional


def _estimate_text_tokens(text: str) -> int:
    """保守估算文本 token：ASCII 约 1，非 ASCII 字符约 2。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in (text or ""))


class ConversationMemory:
    """
    对话记忆 — 滑动窗口实现。

    用法：
        memory = ConversationMemory(system_prompt="你是助手", max_tokens=4096)
        memory.add_user("你好")
        memory.add_assistant("你好！有什么可以帮你？")
        memory.get_context()  # → [{"role": "system", ...}, {"role": "user", ...}, ...]
    """

    def __init__(self, system_prompt: str = "", max_tokens: int = 4096,
                 max_rounds: int = 16):
        self._system_prompt = system_prompt
        self._max_tokens = max(1, int(max_tokens))
        self._max_rounds = max(1, int(max_rounds))
        self._messages: list[dict] = []
        self._summary: str = ""

    def add_user(self, text: str):
        self._messages.append({"role": "user", "content": text})

    def add_assistant(self, text: str):
        self._messages.append({"role": "assistant", "content": text})

    def get_context(self) -> list[dict]:
        """返回完整 context（含 system prompt）。超窗口时自动滑动。"""
        ctx = []
        if self._system_prompt:
            ctx.append({"role": "system", "content": self._system_prompt})
        if self._summary:
            ctx.append({"role": "system", "content": f"[前面的对话摘要] {self._summary}"})
        ctx.extend(self._messages)
        return ctx

    def trim(self):
        """按轮数和 token 预算裁剪最旧对话。

        MemoryManager 传入的 ``max_rounds`` / ``max_tokens`` 必须真实生效；
        旧实现把轮数硬编码成 16 且完全忽略 token 预算，导致配置只是摆设。
        裁剪按 user/assistant 成对移除，避免留下半轮上下文。
        """
        while len(self._messages) > self._max_rounds * 2:
            self._drop_oldest_turn()

        # max_tokens 是完整 context（system + summary + messages）的上限。
        # 固定 system prompt 自身若已超限无法裁剪；除此之外不为“至少一轮”破坏预算。
        while self._messages and self.token_estimate > self._max_tokens:
            self._drop_oldest_turn()

    def _drop_oldest_turn(self) -> None:
        """移除最旧完整轮；异常/遗留不成对数据也不会越界。"""
        if not self._messages:
            return
        self._messages.pop(0)
        if self._messages:
            self._messages.pop(0)

    def summarize_old(self, summarizer_fn=None):
        """
        对半条旧对话生成摘要（需 LLM 回调）。
        summarizer_fn(text) → summary string
        """
        if not summarizer_fn or len(self._messages) < 8:
            return
        # 取前一半消息给 LLM 摘要
        half = len(self._messages) // 2
        old = self._messages[:half]
        text = "\n".join(f"{m['role']}: {m['content']}" for m in old)
        try:
            self._summary = summarizer_fn(text)[:500]
            self._messages = self._messages[half:]
        except Exception:
            pass

    def reset(self):
        self._messages = []
        self._summary = ""

    @property
    def message_count(self) -> int:
        return len(self._messages)

    @property
    def token_estimate(self) -> int:
        """粗略估算完整 context token 数（含 system prompt 与摘要）。"""
        total = _estimate_text_tokens(self._system_prompt)
        total += _estimate_text_tokens(self._summary)
        for message in self._messages:
            total += _estimate_text_tokens(message["content"])
        return total
