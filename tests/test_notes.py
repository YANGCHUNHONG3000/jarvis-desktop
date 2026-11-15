# -*- coding: utf-8 -*-
"""Milestone B1 — Notes 存储层测试（GPT B 分阶段：add/list/get + 幂等 + 原子）

验收（GPT）：
  - add 后可 list/get
  - 重启可读取（全新实例读到同一 store）
  - 相同 source_task_id 重试不重复（幂等防重）
  - 损坏 JSON fail-closed（返回空，不崩溃）
  - 并发写不丢数据
  - 原子落盘（临时文件 + os.replace，无残留）
  - Note 内容逐字保存（不改写）
"""
import os
import json
import threading

import pytest

from tools.notes import Notes


class TestNotesStorage:
    def test_add_then_list_get(self, tmp_path):
        n = Notes(store_path=str(tmp_path / "notes.json"))
        n.add_note("水电账号是1234")
        notes = n.list_notes()
        assert len(notes) == 1
        assert notes[0]["text"] == "水电账号是1234"
        got = n.get_note(notes[0]["id"])
        assert got["text"] == "水电账号是1234"

    def test_restart_readable(self, tmp_path):
        p = str(tmp_path / "notes.json")
        Notes(store_path=p).add_note("记得买牛奶")
        # 重启：全新实例读同一 store
        n2 = Notes(store_path=p)
        notes = n2.list_notes()
        assert any(x["text"] == "记得买牛奶" for x in notes)

    def test_source_task_id_idempotent(self, tmp_path):
        n = Notes(store_path=str(tmp_path / "notes.json"))
        r1 = n.add_note("1234", source_task_id="task-abc")
        r2 = n.add_note("1234", source_task_id="task-abc")
        assert "未重复保存" in r2          # 幂等
        assert len(n.list_notes()) == 1    # 只有一条，无重复落盘

    def test_empty_text_not_saved(self, tmp_path):
        n = Notes(store_path=str(tmp_path / "notes.json"))
        out = n.add_note("   ")
        assert n.list_notes() == []
        assert "为空" in out

    def test_corrupt_store_fails_safe(self, tmp_path):
        p = str(tmp_path / "notes.json")
        with open(p, "w", encoding="utf-8") as f:
            f.write("{ bad json")
        n = Notes(store_path=p)
        assert n.list_notes() == []        # 不崩溃
        # 恢复后可写
        n.add_note("修复测试")
        assert len(n.list_notes()) == 1

    def test_atomic_no_temp_residue(self, tmp_path):
        n = Notes(store_path=str(tmp_path / "notes.json"))
        n.add_note("原子测试")
        files = os.listdir(tmp_path)
        assert any(f == "notes.json" for f in files)
        assert not any(f.startswith("notes.json.") for f in files)  # 无临时残留

    def test_concurrent_writes_no_loss(self, tmp_path):
        n = Notes(store_path=str(tmp_path / "notes.json"))
        # 并发 add 100 条（模拟多线程/重试竞态）
        def worker(i):
            n.add_note(f"note-{i}")
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(n.list_notes(limit=500)) == 50   # 无丢失

    def test_text_saved_verbatim(self, tmp_path):
        # note 内容逐字保存（账号/数字/URL/代码不改写）
        n = Notes(store_path=str(tmp_path / "notes.json"))
        txt = "密码是 AbC_123!@#, 网址 https://x.y/路径?q=1&r=2"
        n.add_note(txt)
        assert n.list_notes()[0]["text"] == txt
