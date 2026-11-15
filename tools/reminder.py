"""
tools/reminder.py — 提醒 Tool（Milestone E + F）

Milestone E：首个真实 Personal Agent 任务闭环载体。
  - set_reminder(text, when) / list_reminders() / complete_reminder(id)

Milestone F（GPT 裁定后实现）：reminder 到期触发/主动通知的状态模型。
  核心：持久化 deadline + crash-safe claim + 确定性任务 ID + 成功交付后确认。
  提醒 status:      pending / completed / cancelled        （区分完成与取消）
  交付流水线:       delivery_state: pending → queued → delivered
                    queued 时持久化确定性 notification_task_id；
                    只有通知任务 SUCCEEDED 才写 delivered + notified_at。
                    重启发现 queued 未完成 → 重新提交同一 task id，去重。

设计原则：
  - 本文件只负责提醒数据的持久化 + 交付状态机 + 确定性任务 ID 派生。
    到期触发的调度编排在外部 ReminderTrigger（依赖倒置，不 import 进 Scheduler）。
  - 纯文本返回（供 LLM/TTS 消费）；无外部依赖，无网络。
  - JSON 落盘用临时文件 + os.replace 原子替换，崩溃不损坏 store。
  - 不 import 真实 LLM；通知路径不调用 DeepSeek。

不动 Runtime / Controller / Queue。
"""
import json
import os
import time
import uuid
import tempfile
import threading

from tools import Tool, ToolExecutionError


def notification_task_id(reminder_id: str) -> str:
    """确定性通知任务 ID：同一 reminder 恒得同一 id（跨重启稳定）。

    供 delivery 去重：重启后发现 queued 未 delivered → 用同一 id 重新提交，
    Scheduler 按 id 去重，避免重复通知。
    """
    return f"ntf-{reminder_id}"


class Reminder:
    name = "reminder"
    description = (
        "管理提醒事项。set_reminder(text, when)：创建提醒，text 是提醒内容，"
        "when 是触发时间描述（如 '明天上午9点' 或 ISO 时间）；"
        "list_reminders()：列出所有提醒；"
        "complete_reminder(id)：标记某个提醒已完成；"
        "cancel_reminder(id)：取消某个提醒（取消后不触发）。"
    )

    def __init__(self, store_path: str = ""):
        if not store_path:
            store_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                      "data", "reminders.json")
        self._path = store_path
        self._lock = threading.RLock()
        self._ensure_store()

    def _ensure_store(self) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        if not os.path.exists(self._path):
            self._write([])

    def _read(self) -> list[dict]:
        self._ensure_store()
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return []          # fail-safe：损坏/缺失 → 空，不崩溃

    def _write(self, items: list[dict]) -> None:
        """原子落盘：临时文件 + os.replace（崩溃不损坏 store）。"""
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self._path),
                                   prefix=os.path.basename(self._path) + ".")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ── 创建 ──

    def set_reminder(self, text: str, when_text: str = "", due_at=None,
                     source_task_id: str = "") -> str:
        """创建提醒。

        Args:
            text: 提醒内容
            when_text: 时间描述原文（供展示）
            due_at: 归一化到期时间戳（epoch 秒）或 None（纯记录，不触发）
        """
        with self._lock:
            items = self._read()
            if source_task_id:
                for item in items:
                    if item.get("source_task_id") == source_task_id:
                        return (f"提醒已存在（source_task_id={source_task_id}），"
                                "未重复创建。")
            rid = f"rm-{uuid.uuid4().hex[:8]}"
            items.append({
                "id": rid,
                "text": text,
                "when_text": when_text,
                "due_at": due_at,                     # float or None
                "status": "pending",                  # pending/completed/cancelled
                "delivery_state": "pending",          # pending/queued/delivered
                "notification_task_id": None,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "notified_at": None,
                "source_task_id": source_task_id or "",
            })
            self._write(items)
        tail = f"（{when_text}）" if when_text else ""
        return f"已设置提醒: {text}{tail}，编号 {rid}"

    def set_reminder_parsed(self, text: str, when: str, now=None, timezone_name: str = "America/New_York"):
        """从自然语言 when 解析 due_at 后创建提醒（GPT：fail-closed）。

        解析失败（含糊）→ 返回结构化错误字符串，不落盘（不假装成功）。
        成功 → 落盘并返回正常确认消息。
        """
        from utils.time_parser import parse_due, TimeParseError
        try:
            due_at = parse_due(when, now=now, timezone_name=timezone_name)
        except TimeParseError as e:
            return (f"无法确定提醒时间，未创建提醒（{e.code}）：{when!r}。"
                    "请用明确时间，如 'in 5 minutes' / '明天上午9点' / ISO 时间。")
        return self.set_reminder(text, when_text=when, due_at=due_at)

    # ── 查询 ──

    def list_reminders(self) -> str:
        items = self._read()
        if not items:
            return "当前没有提醒。"
        lines = []
        for it in items:
            state = {
                "pending": "待触发",
                "completed": "已完成",
                "cancelled": "已取消",
            }.get(it.get("status"), it.get("status", "?"))
            lines.append(f"- {it['id']} [{state}] {it['text']}"
                         + (f"（{it.get('when_text') or it.get('when')}）"
                            if it.get("when_text") or it.get("when") else ""))
        return "\n".join(lines)

    def due_reminders(self, now: float) -> list[dict]:
        """返回到期且应触发（pending + delivery 未 delivered）的提醒。

        排序：due_at 升序 → created_at 升序 → id 升序（确定性，GPT §9）。
        """
        items = self._read()
        due = []
        for it in items:
            d = it.get("due_at")
            if d is None or it.get("status") != "pending":
                continue
            if it.get("delivery_state") == "delivered":
                continue
            if float(d) <= float(now):
                due.append(it)
        due.sort(key=lambda x: (float(x.get("due_at") or 0),
                                x.get("created_at") or "",
                                x.get("id") or ""))
        return due

    # ── 交付流水线（pending → queued → delivered，crash-safe）──

    def notification_task_id(self, reminder_id: str) -> str:
        return notification_task_id(reminder_id)

    def claim_for_delivery(self, reminder_id: str, now: float):
        """到期后 claim：pending → queued，assign 确定性 notification_task_id。

        crash-safe 语义：
          - pending → queued，返回确定性任务 id（首次 claim）
          - 已 queued（上次提交后、delivered 前崩溃）→ 返回【同一】任务 id，
            供重启后重新提交；由 DeliverySink 按 id 去重，保证不重复通知。
          - 已 delivered → 返回 None（终态，不再 claim）
        Returns:
            确定性通知任务 id（str）或 None（不可再 claim）。
        """
        items = self._read()
        for it in items:
            if it["id"] != reminder_id:
                continue
            if it["status"] != "pending" or it.get("delivery_state") == "delivered":
                return None
            if it.get("delivery_state") != "queued":
                it["delivery_state"] = "queued"
                it["notification_task_id"] = notification_task_id(reminder_id)
                self._write(items)
            return notification_task_id(reminder_id)   # queued 也返回同 id（恢复用）
        return None

    def complete_delivery(self, reminder_id: str, success: bool) -> None:
        """通知任务终态确认。

        success=True  (通知任务 SUCCEEDED) → delivered + notified_at
        success=False (通知任务失败)     → 保持 queued，可重试（不发生丢提醒）
        """
        items = self._read()
        for it in items:
            if it["id"] != reminder_id:
                continue
            if success:
                it["delivery_state"] = "delivered"
                it["notified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            # else: 保持 queued，留待重试
            self._write(items)
            return

    # ── 终态标记（完成 / 取消）──

    def complete_reminder(self, id: str) -> str:
        items = self._read()
        for it in items:
            if it["id"] == id:
                it["status"] = "completed"
                self._write(items)
                return f"提醒 {id} 已标记完成。"
        return f"未找到提醒 {id}。"

    def cancel_reminder(self, id: str) -> str:
        items = self._read()
        for it in items:
            if it["id"] == id:
                it["status"] = "cancelled"
                self._write(items)
                return f"提醒 {id} 已取消。"
        return f"未找到提醒 {id}。"

    # ── Tool 契约入口（execute(**kwargs)，供 Executor/ToolRegistry 调用）──

    def execute(self, **kwargs) -> str:
        """Tool 统一入口：根据参数分派。

           execute(text=..., when_text=..., due_at=...) → set_reminder
           execute(list=True) / 无参数                  → list_reminders
           execute(id=...)（状态 pending/completed）    → complete_reminder
           execute(id=..., cancel=True)                 → cancel_reminder
        向后兼容：execute(text=..., when=...) 也接受（when 为展示原文）。
        """
        if kwargs.get("list") or not kwargs:
            return self.list_reminders()
        rid = kwargs.get("id")
        if rid is not None:
            if kwargs.get("cancel"):
                return self.cancel_reminder(rid)
            return self.complete_reminder(rid)
        text = kwargs.get("text", "")
        if not text:
            raise ToolExecutionError(
                "reminder 用法: set_reminder(text, when) / "
                "list_reminders() / complete_reminder(id) / cancel_reminder(id)"
            )
        when_text = kwargs.get("when_text", kwargs.get("when", ""))
        due_at = kwargs.get("due_at")
        # F：给定时而没给 due_at → 用解析器（fail-closed，含糊不落盘）
        if due_at is None and when_text:
            from utils.time_parser import parse_due, TimeParseError
            try:
                due_at = parse_due(when_text)
            except TimeParseError as e:
                raise ToolExecutionError(
                    f"无法确定提醒时间，未创建提醒（{e.code}）：{when_text!r}。"
                    "请用明确时间，如 'in 5 minutes' / '明天上午9点' / ISO 时间。"
                ) from e
        return self.set_reminder(
            text, when_text=when_text, due_at=due_at,
            source_task_id=kwargs.get("source_task_id", ""),
        )


tool = Reminder()
