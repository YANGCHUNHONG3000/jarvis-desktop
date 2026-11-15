"""
deepseek.py — DeepSeek 流式封装
"""
import json
import urllib.request
from typing import Callable, List, Dict
from config import DS_KEY_FILE, DS_MODEL, DS_MAX_TOKENS, DS_TIMEOUT, DS_BASE_URL


class ReasoningWithoutAnswerError(Exception):
    """
    DeepSeek reasoning 模型在一次(含重试)请求中打满 token 预算，
    assistant content 全程为空，但 reasoning_content 有输出。
    即 RFC-003 定义的 ReasoningWithoutAnswer 无法恢复。
    上层(如 planner)收到此异常后决定如何处理，本层不兜底。
    """


# ---- telemetry：纯内存计数器，供诊断/回归测试读取 ----
# 不接 dashboard，只用于回答 "一次 retry 到底解决多大比例"。
_REASONING_STATS = {
    "reasoning_without_answer_count": 0,  # 第一次判定为 ReasoningWithoutAnswer 的次数
    "reasoning_retry_count": 0,           # 实际发起的重试次数
    "reasoning_retry_success_count": 0,   # 重试成功(第二次产出 content)
    "reasoning_retry_failed_count": 0,    # 重试仍 ReasoningWithoutAnswer
}


def get_reasoning_stats() -> dict:
    """返回当前 telemetry 计数器的副本(供测试/诊断)。"""
    return dict(_REASONING_STATS)


class DeepSeekEngine:
    def __init__(self):
        with open(DS_KEY_FILE, "r", encoding="utf-8") as f:
            self._key = f.read().strip()
        self._messages: List[Dict] = []

    def reset(self, system_prompt: str = None):
        self._messages = []
        if system_prompt:
            self._messages.append({"role": "system", "content": system_prompt})

    def stream_chat(self, user_text: str, on_sentence: Callable[[str], None]) -> str:
        """
        流式对话。on_sentence 每遇到一句完整的话就回调。
        返回完整回复文本。
        """
        self._messages.append({"role": "user", "content": user_text})

        body = json.dumps({
            "model": DS_MODEL,
            "messages": self._messages[-6:],
            "max_tokens": DS_MAX_TOKENS,
            "stream": True,
        }).encode("utf-8")

        req = urllib.request.Request(
            DS_BASE_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._key}",
            },
        )

        full_reply = ""
        buffer = ""
        resp = urllib.request.urlopen(req, timeout=DS_TIMEOUT)

        for line in resp:
            line = line.decode("utf-8").strip()
            if not line or line == "data: [DONE]":
                continue
            if not line.startswith("data: "):
                continue
            try:
                data = json.loads(line[6:])
                delta = data["choices"][0]["delta"].get("content", "")
                if not delta:
                    continue
                full_reply += delta
                buffer += delta
                if any(p in buffer for p in "。？！.!?") or len(buffer) >= 15:
                    s = buffer.strip()
                    if s:
                        try:
                            on_sentence(s)
                        except Exception:
                            pass  # 不打断 SSE
                    buffer = ""
            except Exception:
                pass

        if buffer.strip():
            try:
                on_sentence(buffer.strip())
            except Exception:
                pass

        self._messages.append({"role": "assistant", "content": full_reply})
        return full_reply

    def chat_stream(self, conversation: list, text: str):
        """Planner 兼容接口：返回 generator，逐字 yield delta。

        契约（brain/provider.py LLMProvider）：conversation=对话历史（含 system+旧轮次，
        不含当前 user），text=用户最新输入（这里是 Planner 构造的完整 prompt，含
        tools_desc/JSON Schema/规划指令）。两者都发送：
            messages = [*conversation, {role:user, content:text}]

        无状态（GPT 刀2-C2）：历史/上下文由调用方（Planner 从 MemoryManager 取）持有，
        Provider 不维护 self._messages 累计，不 append。reasoning retry 时重发相同 messages
        （不再追加，避免 user,user 重复）。
        """
        import json, urllib.request
        messages = [
            *list(conversation or []),
            {"role": "user", "content": text},
        ]

        body = json.dumps({
            "model": DS_MODEL,
            "messages": messages,
            "max_tokens": DS_MAX_TOKENS,
            "stream": True,
        }).encode("utf-8")

        req = urllib.request.Request(
            DS_BASE_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._key}",
            },
        )

        # 每个“轮次”发起一次独立请求。最多 initial + 1 次 retry。
        full_reply = ""
        did_retry = False
        recovered = False

        for attempt in range(2):
            if attempt > 0:
                did_retry = True
                _REASONING_STATS["reasoning_retry_count"] += 1

            round_reply = ""
            round_reasoning = False
            finish_reason = None
            resp = urllib.request.urlopen(req, timeout=DS_TIMEOUT)

            for line in resp:
                line = line.decode("utf-8").strip()
                if not line or line == "data: [DONE]":
                    continue
                if not line.startswith("data: "):
                    continue
                try:
                    data = json.loads(line[6:])
                    choice = data["choices"][0]
                    delta = choice.get("delta", {})
                    content = delta.get("content", "")
                    rc = delta.get("reasoning_content", "")
                    if rc:
                        round_reasoning = True
                    if content:
                        round_reply += content
                        full_reply += content
                        yield content
                    if choice.get("finish_reason"):
                        finish_reason = choice.get("finish_reason")
                except Exception:
                    pass

            # ReasoningWithoutAnswer 严格判定(RFC-003 §4.1)：
            #   finish_reason == "length" AND content 空 AND reasoning_content 非空
            is_rwoa = (finish_reason == "length" and round_reply == "" and round_reasoning)

            if is_rwoa and attempt == 0:
                _REASONING_STATS["reasoning_without_answer_count"] += 1
                continue  # retry once

            if is_rwoa and attempt == 1:
                _REASONING_STATS["reasoning_retry_failed_count"] += 1
                break  # did_retry=True, recovered 保持 False → 抛异常

            if did_retry:
                # 走到这里说明 retry 的轮次成功产出了 content
                recovered = True
            break

        if recovered:
            _REASONING_STATS["reasoning_retry_success_count"] += 1

        # 无状态：不再 self._messages.append（历史由 MemoryManager 持有）

        if did_retry and not recovered:
            raise ReasoningWithoutAnswerError(
                "reasoning model exhausted token budget twice without "
                "assistant content (finish_reason=length)"
            )


# 兼容别名 — scheduler.py 引用 DeepSeekProvider
DeepSeekProvider = DeepSeekEngine
