"""
factory.py — LLM Provider 工厂（ARCH-002 / RFC-006）

Centralize Provider Creation：把 provider 的创建集中到一个地方。

之前（旧设计）：类式 ProviderFactory + _PROVIDERS 注册表 + register() 动态注册 +
system_prompt/kwargs 透传，并依赖 LLMProvider Protocol、注册未验证的 openclaw。
ARCH-002 重写为最小形态：模块函数 create_provider(name)。

职责铁律（@作者 2026-08-01）：
> The factory owns creation only. It never owns lifecycle, configuration, retry,
> caching, pooling, or dependency injection.

Factory 只负责 name -> provider：
    create_provider("deepseek")      -> DeepSeekProvider()
    create_provider("deterministic") -> DeterministicProvider()
    其他名称                          -> 抛 ValueError（不包装、不降级）

用 if/elif 而非字典：只有两个 Provider 时可读性最好；等 Provider 真的到 8-10+ 个再改
字典（那时修改才有收益，现在提前抽象没有价值）。

只服务已验证的 Provider（deepseek / deterministic）。openclaw / openai / ollama /
replay / cached 等未验证或未入列者不在此注册——验证一个、纳入一个，独立 commit。
"""
from typing import Union

from llm.deepseek import DeepSeekProvider
from llm.deterministic import DeterministicProvider


def create_provider(name: str) -> Union[DeepSeekProvider, DeterministicProvider]:
    """根据名称创建 LLM Provider（ARCH-002：Centralize Provider Creation）。

    Args:
        name: "deepseek" | "deterministic"

    Returns:
        对应 Provider 实例。

    Raises:
        ValueError: 未知 provider 名称（不包装、不降级）。
    """
    if name == "deepseek":
        return DeepSeekProvider()
    if name == "deterministic":
        return DeterministicProvider()
    raise ValueError(
        f"Unknown LLM provider: {name!r}. Available: deepseek, deterministic"
    )
