# -*- coding: utf-8 -*-
"""Story-002 — Memory 存储层测试（长期记忆：remember/list/get + 幂等 + 原子）

验收（同 Notes 纪律）：
  - remember 后可 list/get
  - 重启可读取（全新实例读到同一 store，跨会话保留 = Story-002 核心）
  - 相同 source_task_id 重试不重复（幂等防重）
  - 损坏 JSON fail-closed（返回空，不崩溃）
  - 并发写不丢数据
  - 原子落盘（临时文件 + os.replace，无残留）
  - 内容逐字保存（不改写）
"""
import os
import json
import threading

import pytest

from tools.memory import MemoryStore


class TestMemoryStorage:
    def test_remember_then_list_get(self, tmp_path):
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        m.remember("我叫王小明")
        mems = m.list_memories()
        assert len(mems) == 1
        assert mems[0]["text"] == "我叫王小明"
        got = m.get_memory(mems[0]["id"])
        assert got["text"] == "我叫王小明"

    def test_cross_restart_persistence(self, tmp_path):
        """Story-002 核心：跨会话/跨重启保留（第二天还能记住我）。"""
        p = str(tmp_path / "memories.json")
        MemoryStore(store_path=p).remember("我喜欢喝美式")
        # 重启：全新实例读同一 store
        m2 = MemoryStore(store_path=p)
        mems = m2.list_memories()
        assert any(x["text"] == "我喜欢喝美式" for x in mems)

    def test_source_task_id_idempotent(self, tmp_path):
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        r1 = m.remember("我家住上海", source_task_id="task-mem-1")
        r2 = m.remember("我家住上海", source_task_id="task-mem-1")
        assert "未重复保存" in r2          # 幂等
        assert len(m.list_memories()) == 1  # 只有一条，无重复落盘

    def test_empty_text_not_saved(self, tmp_path):
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        out = m.remember("   ")
        assert m.list_memories() == []
        assert "为空" in out

    def test_corrupt_store_fails_safe(self, tmp_path):
        p = str(tmp_path / "memories.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{ bad json")
        m = MemoryStore(store_path=p)
        assert m.list_memories() == []        # 不崩溃
        # 恢复后可写
        m.remember("修复测试")
        assert len(m.list_memories()) == 1

    def test_content_verbatim_no_rewrite(self, tmp_path):
        """内容逐字保存，不改写。"""
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        text = "账号是 1234，密码 abc-def，注意！"
        m.remember(text)
        assert m.list_memories()[0]["text"] == text

    def test_concurrent_writes_no_loss(self, tmp_path):
        """并发写不丢数据（每线程一条，全部落盘）。"""
        m = MemoryStore(store_path=str(tmp_path / "memories.json"))
        n_threads = 8
        results = []

        def worker(i):
            r = m.remember(f"并发记忆{i}", source_task_id=f"task-{i}")
            results.append(r)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(m.list_memories()) == n_threads

    def test_no_temp_leftover_after_write(self, tmp_path):
        """原子落盘：写后目录无残留临时文件。"""
        d = tmp_path
        m = MemoryStore(store_path=str(d / "memories.json"))
        m.remember("无残留测试")
        leftovers = [f for f in os.listdir(d) if f.startswith("memories.json.")]
        assert leftovers == []
