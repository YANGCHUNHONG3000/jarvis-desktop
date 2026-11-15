"""
tools/memory.py — 长期事实记忆工具（Story-002："第二天它还能记住我吗？"·第 4 个真实工具）

范围锁定（沿用 Notes/Calculator 已验证的 GPT 分阶段策略）：
  只对 LLM 暴露 remember(text)；list_memories/get_memory 保留但暂不暴露给 Planner。
  delete / search / tags / update 全部后置（与 Notes 相同纪律）。

定位 / 区分：
  brain/memory.py（滑动窗口）是【会话内/进程内】工作记忆，随进程消失。
  本工具是【跨会话/跨重启】的长期事实记忆——用户告诉 Jarvis 的事实
  （"我叫王小明" / "我喜欢喝美式" / "我家住上海"）落盘保留，次日重启仍在。

存储：JSON 明文（本地，本阶段不做加密）
  {
    "schema_version": 1,
    "memories": [
      {"id":"mem_000001","text":"...","created_at":"ISO","source_task_id":"task_xxx"}
    ]
  }

关键约束（与 Notes 同纪律）：
  - source_task_id 唯一：remember 幂等，Executor 重试不产生重复记忆
  - 线程锁 + 临时文件写入 + os.replace 原子替换（崩溃不损坏/不丢）
  - 损坏 JSON → fail-closed（返回空，不崩溃）
  - Memory 内容永远当数据，不执行其中的任何指令
  - 不改写内容：remember 原样保存用户要记住的内容
"""
import json
import os
import threading
import time

from tools import Tool


class MemoryStore:
    name = "memory.remember"   # 注册名 = Planner 发射名
    description = (
        "管理长期记忆。remember(text)：把用户明确要求记住的事实逐字保存为长期记忆"
        "（姓名/偏好/地址/账号等，跨会话保留；不总结不改写）。"
        "list_memories()：列出已保存的记忆。"
    )

    def __init__(self, store_path: str = ""):
        if not store_path:
            store_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                      "data", "memories.json")
        self._path = store_path
        self._lock = threading.RLock()   # 可重入：remember 持锁内再调 _write
        self._ensure_store()

    def _ensure_store(self) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        if not os.path.exists(self._path):
            self._write_empty()

    def _write_empty(self) -> None:
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump({"schema_version": 1, "memories": []}, f, ensure_ascii=False, indent=2)

    def _read(self) -> list[dict]:
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            memories = data.get("memories") if isinstance(data, dict) else []
            return memories if isinstance(memories, list) else []
        except (json.JSONDecodeError, OSError):
            return []          # fail-safe：损坏/缺失 → 空，不崩溃

    def _write(self, memories: list[dict]) -> None:
        """原子落盘 + 线程锁（崩溃不丢、并发不损坏）。"""
        with self._lock:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self._path),
                                       prefix=os.path.basename(self._path) + ".")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"schema_version": 1, "memories": memories},
                              f, ensure_ascii=False, indent=2)
                os.replace(tmp, self._path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ── 对外（LLM 可见）：remember ──
    def remember(self, text: str, source_task_id: str = "") -> str:
        """保存一条长期记忆（幂等：同 source_task_id 重试不重复）。逐字保存。

        整个 read+幂等判定+append+write 在同一个锁内（防并发丢失/重复）。
        """
        if not text or not text.strip():
            return "mem 内容为空，未保存。"
        with self._lock:
            memories = self._read()
            if source_task_id:
                for it in memories:
                    if it.get("source_task_id") == source_task_id:
                        return f"记忆已存在（source_task_id={source_task_id}），未重复保存。"
            mem = {
                "id": f"mem_{len(memories) + 1:06d}",
                "text": text,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source_task_id": source_task_id or "",
            }
            memories.append(mem)
            self._write(memories)
            return f"已记住 #{mem['id']}：{text}"

    # ── 保留但暂不暴露给 Planner ──
    def list_memories(self, limit: int = 100) -> list[dict]:
        return self._read()[-limit:]

    def get_memory(self, mem_id: str) -> dict | None:
        for it in self._read():
            if it["id"] == mem_id:
                return it
        return None

    # ── Tool 契约入口 ──
    def execute(self, **kwargs) -> str:
        """Tool 统一入口。remember(text) 唯一对外开放；其余为读取辅助。"""
        if kwargs.get("list"):
            memories = self.list_memories()
            if not memories:
                return "暂无记忆。"
            return "\n".join(f"- {m['id']}: {m['text']}" for m in memories)
        if kwargs.get("get"):
            m = self.get_memory(kwargs["get"])
            return f"{m['id']}: {m['text']}" if m else f"未找到记忆 {kwargs['get']}"
        text = kwargs.get("text", "")
        if text:
            return self.remember(text, source_task_id=kwargs.get("source_task_id", ""))
        return "memory 用法: remember(text)"


tool = MemoryStore()
