"""
test_deepseek_reasoning_recovery.py — RFC-003 Phase 3A regression tests

验证 llm/deepseek.py 的 ReasoningWithoutAnswer 检测 + 一次重试逻辑：
  1. RWOA → retry → success（返回第二次回复，不抛异常）
  2. RWOA → retry → still RWOA（抛 ReasoningWithoutAnswerError）
  3. 正常回复（stop + content）→ 不 retry，零开销
  4. length 但 content 非空（合法截断的局部回答）→ 不进入恢复逻辑
  5. (附加) stop + 空 content + 无 reasoning（合法空回复）→ 不误判

不发起真实网络请求：mock urllib.request.urlopen 注入伪造 SSE 流。
"""
import unittest
from unittest import mock

from llm import deepseek
from llm.deepseek import (
    DeepSeekEngine,
    ReasoningWithoutAnswerError,
    get_reasoning_stats,
    _REASONING_STATS,
)


def _sse_bytes(chunks):
    """把 [{delta:{...}, finish_reason:...}, ...] 转成 SSE 字节行列表。"""
    lines = []
    for delta, finish_reason in chunks:
        payload = {"choices": [{"delta": delta, "finish_reason": finish_reason}]}
        lines.append(f"data: {__import__('json').dumps(payload)}\n".encode("utf-8"))
    lines.append(b"data: [DONE]\n")
    return lines


# 伪造 SSE 流辅助 —— 每种场景一份 chunk 序列
def _round_normal(content="好的，今天天气不错。"):
    """正常回复：content 分片 + finish_reason=stop"""
    return _sse_bytes([
        ({"content": content[:4]}, None),
        ({"content": content[4:]}, None),
        ({}, "stop"),
    ])


def _round_rwoa():
    """ReasoningWithoutAnswer：reasoning 占满，content 全程 null，finish_reason=length"""
    return _sse_bytes([
        ({"role": "assistant", "content": None, "reasoning_content": "我们需要"}, None),
        ({"content": None, "reasoning_content": "理解用户需求"}, None),
        ({}, "length"),
    ])


def _round_length_with_content(content="部分回答出来了"):
    """length 但 content 非空（合法截断的局部回答）——不应当成 RWOA。"""
    return _sse_bytes([
        ({"content": content}, None),
        ({}, "length"),
    ])


def _round_stop_empty_no_reasoning():
    """stop + 空 content + 无 reasoning（合法空回复）——不应当成 RWOA。"""
    return _sse_bytes([
        ({}, "stop"),
    ])


class FakeResp:
    """可迭代的伪 HTTP 响应，逐行产出 SSE 字节。"""
    def __init__(self, lines):
        self._lines = lines
        self._i = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self._i >= len(self._lines):
            raise StopIteration
        line = self._lines[self._i]
        self._i += 1
        return line


class ReasoningRecoveryTest(unittest.TestCase):

    def setUp(self):
        self._saved_stats = dict(_REASONING_STATS)
        # 每个测试用独立的 engine（干净的 _messages）
        self.engine = DeepSeekEngine()
        # 避免真实读 key 文件 —— 覆盖为假 key
        self.engine._key = "sk-test-fake-key"

    def tearDown(self):
        _REASONING_STATS.clear()
        _REASONING_STATS.update(self._saved_stats)

    def _run(self, responses):
        """用给定响应序列驱动 chat_stream 到耗尽，返回 (yield 拼接串, 异常或 None)。"""
        with mock.patch("urllib.request.urlopen", side_effect=responses) as m:
            gen = self.engine.chat_stream([], "帮我查一下今天天气怎么样")
            collected = ""
            err = None
            try:
                for delta in gen:
                    collected += delta
            except ReasoningWithoutAnswerError as e:
                err = e
            return collected, err, m.call_count

    # ---- Test 1：RWOA → retry → success ----
    def test_rwoa_retry_success(self):
        collected, err, calls = self._run([FakeResp(_round_rwoa()), FakeResp(_round_normal())])
        self.assertIsNone(err)
        self.assertEqual(collected, "好的，今天天气不错。")
        self.assertEqual(calls, 2, "应恰好发起两次请求(初始+retry)")
        s = get_reasoning_stats()
        self.assertEqual(s["reasoning_without_answer_count"], 1)
        self.assertEqual(s["reasoning_retry_count"], 1)
        self.assertEqual(s["reasoning_retry_success_count"], 1)
        self.assertEqual(s["reasoning_retry_failed_count"], 0)

    # ---- Test 2：RWOA → retry → still RWOA → 抛异常 ----
    def test_rwoa_retry_still_empty_raises(self):
        collected, err, calls = self._run([FakeResp(_round_rwoa()), FakeResp(_round_rwoa())])
        self.assertIsInstance(err, ReasoningWithoutAnswerError)
        self.assertEqual(collected, "", "两次都空，不应 yield 任何内容")
        self.assertEqual(calls, 2)
        s = get_reasoning_stats()
        self.assertEqual(s["reasoning_without_answer_count"], 1)
        self.assertEqual(s["reasoning_retry_count"], 1)
        self.assertEqual(s["reasoning_retry_success_count"], 0)
        self.assertEqual(s["reasoning_retry_failed_count"], 1)

    # ---- Test 3：正常回复 → 不 retry，零开销 ----
    def test_normal_reply_no_retry(self):
        collected, err, calls = self._run([FakeResp(_round_normal())])
        self.assertIsNone(err)
        self.assertEqual(collected, "好的，今天天气不错。")
        self.assertEqual(calls, 1, "正常回复不应 retry")
        s = get_reasoning_stats()
        self.assertEqual(sum(s.values()), 0, "正常路径所有计数器应为 0")

    # ---- Test 4：length 但 content 非空 → 不进入恢复逻辑 ----
    def test_length_with_content_not_rwoa(self):
        collected, err, calls = self._run([FakeResp(_round_length_with_content())])
        self.assertIsNone(err)
        self.assertEqual(collected, "部分回答出来了")
        self.assertEqual(calls, 1, "content 非空时即使 length 也不 retry")
        s = get_reasoning_stats()
        self.assertEqual(s["reasoning_without_answer_count"], 0, "不是所有 length 都是异常")

    # ---- Test 5（附加）：stop + 空 + 无 reasoning → 合法空，不误判 ----
    def test_stop_empty_no_reasoning_not_rwoa(self):
        collected, err, calls = self._run([FakeResp(_round_stop_empty_no_reasoning())])
        self.assertIsNone(err, "合法空回复不应抛异常")
        self.assertEqual(collected, "")
        self.assertEqual(calls, 1, "合法空回复不应 retry")
        s = get_reasoning_stats()
        self.assertEqual(s["reasoning_without_answer_count"], 0)


if __name__ == "__main__":
    unittest.main()
