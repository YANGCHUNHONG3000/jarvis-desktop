"""
deterministic.py — Deterministic LLM Provider（RFC-005，Constant Provider）

ARCH-001 注入就绪后的第一个 Provider 消费者。

架构定位（@作者 2026-08-01）：这不是 "Fake LLM"。DeepSeek / Deterministic / Replay / Cached
都是**同一家族的 Provider**——Brain（TaskScheduler）根本不区分谁真谁假。它叫
DeterministicProvider：一个符合 Provider 契约的、确定性的实现，不是为测试存在的桩。

设计原则：**The provider is prompt-agnostic.**

关键事实：`chat_stream(history, prompt)` 的 `prompt` 是 Planner 拼接后的**完整 LLM Prompt**
（含 system role / 历史 / 工具描述模板），不是用户原始输入。因此任何基于 prompt 内容的区分
都会绑定产品 Prompt 模板——system prompt 改一句、tool 描述换序、planner 重构，都要跟着改。
这违反"测试平台不要依赖产品 Prompt"的架构原则。

所以本 Provider 收起什么 prompt 都返回同一个固定回复：

    chat_stream(history, prompt) -> yield "Test response."

没有 if / contains / lookup / dict / UNSUPPORTED。所有 prompt 都"支持"——因为不存在
"不支持的 prompt"这个概念。确定性是绝对的。

用法（注入，无需改 Brain）：
    provider = DeterministicProvider()
    bd = BrainDispatcher(provider=provider)
"""


class DeterministicProvider:
    """Constant Provider：任何 prompt → 固定回复。Prompt-agnostic（RFC-005）。"""

    def reset(self, system_prompt: str) -> None:
        """与 DeepSeek 对齐（ARCH-001 注入契约）。无状态，忽略入参。"""
        pass

    def chat_stream(self, history: list, prompt: str):
        """
        Planner 兼容接口（同 DeepSeek 签名）：生成器，逐段 yield delta。

        无论 prompt 是什么，都 yield 同一固定回复。生成器语义对齐 DeepSeek 的
        SSE 逐 delta；consumer 拼接后 strip() 得到 "Test response."。
        """
        yield "Test response."
