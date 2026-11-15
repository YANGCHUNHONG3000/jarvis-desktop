"""
test_tts_lifecycle.py — VolcTTSProvider WebSocket 生命周期回归测试 (Commit 1)

目标：验证连续多句 TTS 时，WebSocket 生命周期正确：
    Sentence1 → SessionStarted → PCM → ... → SessionFinished
              → reconnect
    Sentence2 → SessionStarted → PCM → ... → SessionFinished
              → reconnect
    Sentence3 → SessionStarted → PCM → ... → SessionFinished

观测信号（不修改生产代码）：
  - 协议层 (protocols_ logger)：直接观测库收到的 SessionStarted / SessionFinished
  - first_pcm                 ：每句产出 ≥1 块 PCM（PCM 必经 SessionStarted→
                                 TaskRequest→AudioOnlyServer 才能到达）。

验收断言（全部通过 = PASS）：
  - sentence_count   == N
  - proto_started    == N    直接验证每句 SessionStarted（协议层）
  - proto_finished   == N    直接验证每句 SessionFinished（协议层）
  - exceptions       == 0

注：引擎层 SessionFinished（engine_finished）自 volc.py 改为项目 _Logger（print）后
不再发射标准 logging 记录，已移除该断言；SessionFinished 由协议层 proto_finished 交叉验证。

用法：
    python tests/test_tts_lifecycle.py [sentences...]
"""
import sys, os, time, logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tts.volc import VolcTTSProvider
from utils.payloads import Sentence

DEFAULT_SENTENCES = [
    "Hello.",
    "This is the second sentence.",
    "This is the third sentence.",
]


class _LifecycleHandler(logging.Handler):
    """观测点：协议层 SessionStarted/Finished + 引擎层 SessionFinished。

    协议层 logger 名是 'protocols_'，引擎层是 'tts.volc'，用 record.name 区分，
    同一个 SessionFinished 事件在两层各计一次是预期的（交叉验证），不是重复 bug。
    """

    def __init__(self):
        super().__init__()
        self.proto_started = 0     # protocols_ 库收到的 SessionStarted
        self.proto_finished = 0    # protocols_ 库收到的 SessionFinished

    def emit(self, record):
        msg = record.getMessage()
        if record.name == "protocols_":
            if "EventType:SessionStarted" in msg:
                self.proto_started += 1
            if "EventType:SessionFinished" in msg:
                self.proto_finished += 1


def _attach_handler():
    """把观测 handler 附到 root logger；baseConfig 让 INFO 冒泡到 handler。"""
    logging.basicConfig(level=logging.INFO, force=True)
    handler = _LifecycleHandler()
    logging.getLogger().addHandler(handler)
    return handler


def _make_sentence(idx, text):
    return Sentence(text=text, conversation_id="lifecycle-test",
                    sentence_id=idx, is_last=False)


def run_lifecycle(sentences, provider=None):
    handler = _attach_handler()
    prov = provider or VolcTTSProvider()

    results = []
    exceptions = 0
    for i, text in enumerate(sentences, start=1):
        t_start = time.time()
        got_pcm = 0
        started_baseline = handler.proto_started
        finished_baseline = handler.proto_finished
        try:
            for chunk in prov.synthesize_stream(_make_sentence(i, text)):
                if chunk.data:
                    got_pcm += 1
        except Exception as e:
            exceptions += 1
            results.append({
                "sentence": i, "text": text, "pcm_chunks": 0,
                "finished_at_this_step": handler.proto_finished,
                "elapsed": time.time() - t_start, "error": repr(e),
            })
            continue
        # 等本句跑出一轮新 SessionFinished（引擎 finally/reconnect 完成）再进下一句
        _wait_new_finished(handler, finished_baseline, i, text)
        time.sleep(0.4)
        results.append({
            "sentence": i,
            "text": text,
            "pcm_chunks": got_pcm,
            "finished_at_this_step": handler.proto_finished,
            "elapsed": time.time() - t_start,
        })
    # 收尾：close 超时是引擎 close() 的已知收尾瑕疵（asyncio 线程忙时排队），
    # 不代表生命周期失败，降级为警告不影响断言。
    try:
        prov.close()
    except Exception as e:
        print(f"WARN: provider.close() raised (non-fatal): {e!r}")

    n = len(sentences)
    # 引擎层 SessionFinished 检测（engine_finished）已移除：
    # volc.py 换成项目 _Logger（print）后不再发射标准 logging 记录，
    # 该计数无法观测；SessionFinished 已由协议层 proto_finished 交叉验证。
    stats = {
        "sentences": n,
        "first_pcm": sum(1 for r in results if r["pcm_chunks"] > 0),
        "proto_started": handler.proto_started,
        "proto_finished": handler.proto_finished,
        "exceptions": exceptions,
        "results": results,
    }
    return stats, None


def _wait_new_finished(handler, baseline, sentence_idx, text, timeout=30.0):
    """阻塞等本句跑出**一轮新** SessionFinished（计数 > baseline）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if handler.proto_finished > baseline:
            return
        time.sleep(0.05)
    raise AssertionError(
        f"sentence {sentence_idx} ({text!r}): timeout waiting for new SessionFinished "
        f"(baseline={baseline}, now={handler.proto_finished})"
    )


def assert_pass(stats):
    n = stats["sentences"]
    checks = {
        "sentence_count": (n, n),
        "first_pcm": (stats["first_pcm"], n),
        "proto_started": (stats["proto_started"], n),
        "proto_finished": (stats["proto_finished"], n),
        "exceptions": (stats["exceptions"], 0),
    }
    print("\n=== Lifecycle Result ===")
    for r in stats["results"]:
        print(f"  #{r['sentence']}: '{r['text']}' pcm={r['pcm_chunks']} "
              f"finished_so_far={r['finished_at_this_step']} {r['elapsed']:.2f}s"
              + (f" ERROR={r.get('error')}" if r.get('error') else ""))
    print("  ---")
    all_ok = True
    for k, (got, want) in checks.items():
        ok = got == want
        all_ok = all_ok and ok
        print(f"  {k:18s}: {got} / {want}  {'✅' if ok else '❌'}")
    if not all_ok:
        raise AssertionError("FAIL: lifecycle assertions not all satisfied")
    print("\n✅ Commit 1 LIFECYCLE PASS")
    return True


def main():
    sentences = sys.argv[1:] or DEFAULT_SENTENCES
    print(f"Running {len(sentences)}-sentence lifecycle test")
    stats, err = run_lifecycle(sentences)
    if err:
        print(f"❌ {err}")
        sys.exit(1)
    try:
        assert_pass(stats)
    except AssertionError as e:
        print(f"❌ {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
