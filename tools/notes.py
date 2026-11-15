"""
tools/notes.py — 本地笔记工具（Milestone B：第二个真实工具，GPT 分阶段 v1）

范围锁定（GPT B 裁定）：
  只对 LLM 暴露 add_note(text)；list_notes/get_note 保留但暂不暴露给 Planner。
  delete / search / tags / update 全部后置（delete 涉及确认/软删除/审计，
  search 会提前碰到 Memory/检索边界，留独立 commit）。

存储：JSON 明文（本地，本阶段不做加密）
  {
    "schema_version": 1,
    "notes": [
      {"id":"note_xxx","text":"...","created_at":"ISO","source_task_id":"task_xxx"}
    ]
  }

关键约束（GPT）：
  - source_task_id 唯一：add_note 幂等，Executor 重试不产生重复笔记
  - 线程锁 + 临时文件写入 + os.replace 原子替换（崩溃不损坏/不丢）
  - 损坏 JSON → fail-closed（返回空，不崩溃）
  - Note 内容永远当数据，不执行其中的任何指令
  - 不改写内容：add_note 原样保存用户要存的内容
"""
import json
import os
import threading
import time

from tools import Tool


class Notes:
    name = "notes.add_note"   # 注册名 = Planner 发射名（GPT: _REQUIRED_ARGS['notes.add_note']）
    description = (
        "管理本地笔记。add_note(text)：把一段内容保存为笔记（逐字保存，"
        "不总结不改写）；list_notes()：列出最近笔记；get_note(id)：读取单条。"
    )

    def __init__(self, store_path: str = ""):
        if not store_path:
            store_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                      "data", "notes.json")
        self._path = store_path
        self._lock = threading.RLock()   # 可重入：add_note 持锁内再调 _write
        self._ensure_store()

    def _ensure_store(self) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        if not os.path.exists(self._path):
            self._write_empty()

    def _write_empty(self) -> None:
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump({"schema_version": 1, "notes": []}, f, ensure_ascii=False, indent=2)

    def _read(self) -> list[dict]:
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            notes = data.get("notes") if isinstance(data, dict) else []
            return notes if isinstance(notes, list) else []
        except (json.JSONDecodeError, OSError):
            return []          # fail-safe：损坏/缺失 → 空，不崩溃

    def _write(self, notes: list[dict]) -> None:
        """原子落盘 + 线程锁（崩溃不丢、并发不损坏）。"""
        with self._lock:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self._path),
                                       prefix=os.path.basename(self._path) + ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"schema_version": 1, "notes": notes},
                              f, ensure_ascii=False, indent=2)
                os.replace(tmp, self._path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ── 对外（LLM 可见）：add_note ──
    def add_note(self, text: str, source_task_id: str = "") -> str:
        """保存一条笔记（幂等：同 source_task_id 重试不重复）。逐字保存。

        整个 read+幂等判定+append+write 在同一个锁内（防并发丢失/重复）。
        """
        if not text or not text.strip():
            return "note 内容为空，未保存。"
        with self._lock:
            notes = self._read()
            if source_task_id:
                for it in notes:
                    if it.get("source_task_id") == source_task_id:
                        return f"笔记已存在（source_task_id={source_task_id}），未重复保存。"
            note = {
                "id": f"note_{len(notes) + 1:06d}",
                "text": text,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source_task_id": source_task_id or "",
            }
            notes.append(note)
            self._write(notes)
            return f"已保存笔记 #{note['id']}：{text}"

    # ── 保留但暂不暴露给 Planner ──
    def list_notes(self, limit: int = 20) -> list[dict]:
        return self._read()[-limit:]

    def get_note(self, note_id: str) -> dict | None:
        for it in self._read():
            if it["id"] == note_id:
                return it
        return None

    # ── Tool 契约入口 ──
    def execute(self, **kwargs) -> str:
        """Tool 统一入口。add_note(text) 唯一对外开放；其余为读取辅助。

           execute(text=...)            → add_note
           execute(list=True)           → list_notes 文本化（调试/内部）
           execute(get=id)              → get_note 文本化
        """
        if kwargs.get("list"):
            notes = self.list_notes()
            if not notes:
                return "暂无笔记。"
            return "\n".join(f"- {n['id']}: {n['text']}" for n in notes)
        if kwargs.get("get"):
            n = self.get_note(kwargs["get"])
            return f"{n['id']}: {n['text']}" if n else f"未找到笔记 {kwargs['get']}"
        text = kwargs.get("text", "")
        if text:
            return self.add_note(text, source_task_id=kwargs.get("source_task_id", ""))
        return "notes 用法: add_note(text)"


tool = Notes()
