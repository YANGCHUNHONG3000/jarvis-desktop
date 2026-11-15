"""Unified read model for personal affairs.

The write-side stores (reminders, notes, and long-term memories) predate the
Skill layer and intentionally keep their own persistence contracts.  This
Tool is the missing read-side connection: conversational questions are
answered from durable Tool state instead of from the LLM's recollection of a
previous sentence.

It does not execute text found in a store and it never mutates data.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from tools.memory_recall import _query_terms
from tools.reminder import Reminder


_GENERIC_LIST_MARKERS = (
    "有什么要做", "有哪些要做", "有什么事", "有哪些事", "有什么事项",
    "有哪些事项", "我的事项", "我的待办", "待办事项", "todo", "to do",
)
_LATEST_STATUS_MARKERS = (
    "设置了吗", "设好了吗", "成功了吗", "记下来了吗", "记下了吗",
    "刚才设置", "刚才那个", "有没有设置", "是否设置", "did you set",
)


class AffairsQuery:
    """Read-only, durable view of commitments and their reminder state."""

    name = "affairs.query"
    description = (
        "查询真实的个人事务和提醒状态。用户问‘我有什么要做的’、‘有哪些待办’、"
        "‘刚才设置成功了吗’或某件事是否已记录时调用。query 是用户原问题；"
        "只读本地持久化数据，不凭聊天历史猜测。"
    )

    def __init__(self, reminder_path: str = "", timezone_name: str = "America/New_York"):
        self._reminders = Reminder(store_path=reminder_path)
        self._timezone_name = timezone_name

    @staticmethod
    def _is_generic_list(query: str) -> bool:
        lowered = (query or "").lower()
        return any(marker in lowered for marker in _GENERIC_LIST_MARKERS)

    @staticmethod
    def _is_latest_status(query: str) -> bool:
        lowered = (query or "").lower()
        return any(marker in lowered for marker in _LATEST_STATUS_MARKERS)

    @staticmethod
    def _rank(query: str, items: list[dict]) -> list[dict]:
        terms = _query_terms(query)
        ranked: list[tuple[int, int, dict]] = []
        for index, item in enumerate(items):
            score = len(terms & _query_terms(str(item.get("text", ""))))
            if score:
                ranked.append((score, index, item))
        ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return [row[2] for row in ranked]

    def _format_due(self, due_at) -> str:
        if due_at is None:
            return "未设置时间"
        try:
            tz = ZoneInfo(self._timezone_name)
            due = datetime.fromtimestamp(float(due_at), tz)
            today = datetime.now(tz).date()
            if due.date() == today:
                return due.strftime("今天%H:%M")
            return due.strftime("%Y年%m月%d日%H:%M")
        except (TypeError, ValueError, OSError):
            return "时间数据异常"

    def _format_item(self, item: dict) -> str:
        status = item.get("status", "pending")
        delivery = item.get("delivery_state", "pending")
        if status == "completed":
            state_text = "已完成"
        elif status == "cancelled":
            state_text = "已取消"
        elif delivery == "delivered":
            state_text = "提醒已经播报，事项还未标记完成"
        elif delivery == "queued":
            state_text = "提醒正在等待播报"
        else:
            state_text = "提醒还未播报"
        return f"{item.get('text', '')}，{self._format_due(item.get('due_at'))}，{state_text}"

    def query(self, query: str = "", include_completed: bool = False, limit: int = 10) -> str:
        items = self._reminders._read()
        if not items:
            return "你目前没有记录中的待办或提醒。"

        if not include_completed:
            active = [item for item in items if item.get("status", "pending") == "pending"]
        else:
            active = list(items)

        if self._is_latest_status(query):
            matches = [items[-1]]
            response_kind = "latest"
        elif not query or self._is_generic_list(query):
            matches = list(reversed(active))
            response_kind = "list"
        else:
            matches = self._rank(query, active)
            if not matches and include_completed:
                matches = self._rank(query, items)
            response_kind = "specific"

        if not matches:
            return "没有找到相关的待办或提醒。"

        safe_limit = max(1, min(int(limit), 20))
        matches = matches[:safe_limit]
        formatted = [self._format_item(item) for item in matches]
        if response_kind == "latest":
            return "刚才的提醒确实已经保存：" + formatted[0] + "。"
        if response_kind == "specific":
            return "找到了：" + "；".join(formatted) + "。"
        titles = "、".join(str(item.get("text", "")) for item in matches)
        delivered_count = sum(
            item.get("delivery_state") == "delivered" for item in matches
        )
        waiting = [
            item for item in matches
            if item.get("delivery_state", "pending") != "delivered"
        ]
        details: list[str] = []
        if delivered_count:
            details.append(f"其中{delivered_count}件的提醒已经播报")
        if waiting:
            waiting_text = "、".join(
                f"{item.get('text', '')}的提醒在{self._format_due(item.get('due_at'))}"
                for item in waiting
            )
            details.append(waiting_text + "，目前还没播报")
        suffix = "。" if not details else "。" + "；".join(details) + "。"
        return f"你还有{len(matches)}件未完成的事：{titles}" + suffix

    def execute(self, query: str = "", include_completed: bool = False,
                limit: int = 10, **kwargs) -> str:
        return self.query(query=query, include_completed=include_completed, limit=limit)


tool = AffairsQuery()
