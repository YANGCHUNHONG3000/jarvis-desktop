"""
selection.py — TTS Provider Selection（ARCH-008 / RFC-009）

Provide one explicit place that decides which provider is instantiated.

架构铁律（@作者 2026-08-01）：
1. Selection returns provider names only. It never creates providers.
2. Selection never validates or falls back. Validation belongs exclusively to
   Factory/Registry.
3. Provider names originate from future Selection Sources (ARCH-010), not from
   Selection itself.

当前无外部输入（ARCH-010 之前），只返回硬编码默认名 "volc"。
函数价值：收拢决策点 + 留选型接缝（未来 ENV/CLI/config 从 Source 喂入，此处仍只决策）。

用法（Caller 组合，非本函数创建）：
    from tts.selection import select_tts_provider
    from tts.registry import TTSProviderRegistry
    provider = TTSProviderRegistry.create(select_tts_provider())
"""


def select_tts_provider() -> str:
    """返回默认 TTS Provider 名字（Selection，非创建，非验证）。

    Returns:
        "volc"

    注意：只返回名字。创建（TTSProviderRegistry.create）与验证（KeyError/ValueError）
    都在 Registry；此处不 fallback、不 try/except、不校验。
    """
    return "volc"
