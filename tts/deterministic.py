"""
deterministic.py — Deterministic TTS Provider（RFC-008）

ARCH-006：引入一个确定性 TTS Provider，让现有 TTSWorker 完整跑通 Sentence 生命周期
而不依赖 Volc / 网络 / 硬件。

架构定位（@作者 2026-08-01）：这不是 "Fake TTS"。Volc / Deterministic 是**同一家族**
的 Provider——Worker 不区分谁真谁假。它叫 DeterministicTTSProvider：一个符合 Provider
契约的、确定性的实现，不是为测试存在的桩。

设计原则：**The provider exercises the pipeline, not the audio.**

Smoke 验证的是 "Sentence 是否完成"（START→DONE），不验证语音内容或音色。
本 Provider 生成固定 10ms 静音 PCM（24kHz / 16bit little-endian / mono），
满足 Worker 的非空音频契约，不睡眠 / 不联网 / 不播放。

关键契约（RFC-008 §3，观察到的契约而非实现细节）：必须满足当前 TTSWorker 消费契约，
产出使 Worker 能发出正常 TTS_STARTED → TTS_DONE 生命周期所需的最小流。
当前实现下：恰好 yield 一帧非空 PCM（is_last=True）；Worker 负责最终 EOS。

用法（注入，无需改 Worker）：
    provider = DeterministicTTSProvider()
    worker = TTSWorker(provider=provider)
"""

from utils.payloads import Sentence, PCMChunk
from tts.registry import TTSProviderRegistry


class DeterministicTTSProvider:
    """Deterministic TTS Provider：任意 Sentence → 立即完成（一帧终端 chunk）。"""

    def synthesize_stream(self, sentence: Sentence):
        """
        Worker 兼容接口（同 VolcTTSProvider 签名，duck typing）：生成器，yield PCMChunk。

        恰好 yield 一帧 480 字节静音 PCM（240 个 16bit 样本，is_last=True）：
        - 经 Worker 的 legacy Session adapter 进入音频队列
        - Worker 发出 TTS_STARTED，正常完成后写入 EOS 并发出 TTS_DONE

        无状态，忽略文本内容，任何 Sentence 都"立即完成"。
        """
        yield PCMChunk(
            data=b"\x00\x00" * 240,
            conversation_id=sentence.conversation_id,
            sentence_id=sentence.sentence_id,
            chunk_index=0,
            is_last=True,
        )


# ── RFC-008/ARCH-006：注册进 Registry（与 volc / cosyvoice / fishspeech 同模式，幂等）──
# 生产/测试经 TTSProviderRegistry.create("deterministic") 创建。只注册类。
TTSProviderRegistry.register("deterministic", DeterministicTTSProvider)
