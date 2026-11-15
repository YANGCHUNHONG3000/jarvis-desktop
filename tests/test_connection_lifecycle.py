"""test_connection_lifecycle.py — Phase 2：验证 Connect on Demand（每句独立连接）。

设计目标（RFC-002 §5.2，refactor: establish TTS connections on demand）：
    连接改为惰性/按句建立 —— 任何空闲不持有连接，连接寿命 = 单句合成（几秒），
    消除 ConnectionStarted→StartSession 143s 空档的故障窗口。

本 Harness 验证的核心不变量：
    connect 次数 == 句子数
    session 次数 == 句子数
    （每句一次独立 ConnectionStarted / SessionStarted / SessionFinished）

若某人改回"全局复用连接"或"连接复用"，ConnectionStarted 次数会变成 1（或 < N），
本测试第一时间报警。这与 test_tts_lifecycle（看生命周期正常）互补 —— 那个测"sentence
能过"，这个测"连接确实是按句建立的"。

观测机制（沿用 test_tts_lifecycle 同款，可靠）：
    通过标准 logging 的 protocols_ 记录（第三方 Volc SDK 用标准 logging 打协议事件），
    统计 ConnectionStarted / SessionStarted / SessionFinished 各出现几次。

说明：此测试需真实连接火山（同 test_tts_lifecycle）。close 不产生服务端协议事件，
由"ConnectStarted 次数 == 句数（连接不累积复用）"间接保证"每句后已 close"。

用法：
    python tests/test_connection_lifecycle.py

退出码：0 = 通过；1 = 失败。
"""
import sys
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class _ConnLifecycleHandler(logging.Handler):
    """抓 protocols_ 标准 logging 记录，数连接/会话生命周期事件。"""

    def __init__(self):
        super().__init__()
        self.connections = 0   # ConnectionStarted
        self.sessions_started = 0  # SessionStarted
        self.sessions_finished = 0  # SessionFinished

    def emit(self, record):
        msg = record.getMessage()
        if record.name != "protocols_":
            return
        if "EventType:ConnectionStarted" in msg:
            self.connections += 1
        elif "EventType:SessionStarted" in msg:
            self.sessions_started += 1
        elif "EventType:SessionFinished" in msg:
            self.sessions_finished += 1


def _run_sentences(handler, sentences):
    """用真实 VolcTTSProvider 合成 N 句，句间留足间隔确保连接逐句建立。"""
    from tts.volc import VolcTTSProvider
    from utils.payloads import Sentence

    provider = VolcTTSProvider()
    results = []
    for i, text in enumerate(sentences):
        sentence = Sentence(
            text=text,
            conversation_id=f"lifecycle-{i}",
            sentence_id=i,
            is_last=(i == len(sentences) - 1),
            interruptible=True,
        )
        chunks = 0
        for _ in provider.synthesize_stream(sentence):
            chunks += 1
        results.append(chunks)
    return results


def main() -> int:
    sentences = ["Hello.", "Second sentence for connection lifecycle."]

    handler = _ConnLifecycleHandler()
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    logging.getLogger("protocols_").setLevel(logging.INFO)

    results = _run_sentences(handler, sentences)

    n = len(sentences)
    print("\n=== Connection Lifecycle Result ===")
    for i, c in enumerate(results):
        print(f"  #{i+1}: '{sentences[i]}' pcm={c}")
    print("  ---")
    print(f"  connections      : {handler.connections} / {n}  (必须 == 句数, Connect on Demand)")
    print(f"  sessions_started : {handler.sessions_started} / {n}")
    print(f"  sessions_finished: {handler.sessions_finished} / {n}")

    ok = True
    checks = {
        "connect == 句数 (每句独立连接)": (handler.connections, n),
        "session_started == 句数": (handler.sessions_started, n),
        "session_finished == 句数": (handler.sessions_finished, n),
        "每句都产出 PCM": (sum(1 for c in results if c > 0), n),
    }
    for name, (got, want) in checks.items():
        status = "✅" if got == want else "❌"
        print(f"  {status} {name}: {got} / {want}")
        if got != want:
            ok = False

    if ok:
        print("\n✅ CONNECTION LIFECYCLE PASS")
        return 0
    print("\n❌ CONNECTION LIFECYCLE FAIL")
    return 1


if __name__ == "__main__":
    sys.exit(main())
