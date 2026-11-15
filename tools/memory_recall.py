"""长期记忆检索工具（M17 最小读取闭环）。

只读 ``tools.memory.MemoryStore`` 已落盘的事实。Memory 内容始终作为数据返回，
不执行其中的指令；无相关结果时 fail-closed，不把整库无差别暴露给 Planner。
"""
from __future__ import annotations

import re

from tools import ToolExecutionError
from tools.memory import MemoryStore


def _query_terms(text: str) -> set[str]:
    """提取英文词和中文二元组，支持短句的轻量本地相关性匹配。"""
    normalized = (text or "").lower().strip()
    words = set(re.findall(r"[a-z0-9_]+", normalized))
    # 去掉只表达问句结构/人称的英文词，避免仅因 ``my``/``is`` 命中并泄露
    # 无关记忆。中文用二元组，问句虚词通常不会与事实正文形成匹配。
    words -= {
        "a", "an", "the", "am", "is", "are", "was", "were",
        "i", "me", "my", "you", "your", "what", "which", "who",
        "do", "does", "did", "can", "could", "remember", "recall",
    }
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", normalized)
    bigrams: set[str] = set()
    for run in cjk_runs:
        if len(run) == 1:
            bigrams.add(run)
        else:
            bigrams.update(run[i:i + 2] for i in range(len(run) - 1))
    return words | bigrams


class MemoryRecall:
    name = "memory.recall"
    description = (
        "检索用户以前明确要求保存的长期记忆。recall(query)：按问题查找相关事实，"
        "例如用户问‘你记得我叫什么吗’或‘我喜欢喝什么’时使用。只读，不修改记忆。"
    )

    def __init__(self, store_path: str = ""):
        self._store = MemoryStore(store_path=store_path)

    def recall(self, query: str, limit: int = 5) -> str:
        if not query or not query.strip():
            raise ToolExecutionError("memory.recall 缺少 query")

        query_terms = _query_terms(query)
        ranked: list[tuple[int, int, dict]] = []
        memories = self._store.list_memories(limit=100)
        for index, memory in enumerate(memories):
            score = len(query_terms & _query_terms(str(memory.get("text", ""))))
            if score > 0:
                ranked.append((score, index, memory))

        if not ranked:
            return "未找到相关长期记忆。"

        safe_limit = max(1, min(int(limit), 10))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        matches = [item[2] for item in ranked[:safe_limit]]
        return "相关长期记忆：\n" + "\n".join(
            f"- {item.get('text', '')}" for item in matches
        )

    def execute(self, query: str = "", limit: int = 5, **kwargs) -> str:
        return self.recall(query=query, limit=limit)


tool = MemoryRecall()
