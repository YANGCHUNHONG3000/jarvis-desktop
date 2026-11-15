"""
registry.py — TTS Provider Registry

通过 TTS_PROVIDER 配置键选择 Provider，支持注册/创建/列举。
"""
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tts.provider import TTSProvider


class TTSProviderRegistry:
    """TTS Provider 注册表。"""

    _providers: dict[str, type['TTSProvider']] = {}

    @classmethod
    def register(cls, name: str, provider_cls: type['TTSProvider']):
        """注册 Provider 类。"""
        cls._providers[name] = provider_cls

    @classmethod
    def create(cls, name: str, **kwargs) -> 'TTSProvider':
        """根据名称创建 Provider 实例。"""
        if name not in cls._providers:
            raise KeyError(
                f"Unknown TTS provider: {name!r}. "
                f"Available: {', '.join(cls.list_providers())}"
            )
        return cls._providers[name](**kwargs)

    @classmethod
    def list_providers(cls) -> list[str]:
        """列出所有已注册的 Provider 名称。"""
        return list(cls._providers.keys())

    @classmethod
    def get_class(cls, name: str) -> type['TTSProvider'] | None:
        """获取 Provider 类（不实例化）。"""
        return cls._providers.get(name)
