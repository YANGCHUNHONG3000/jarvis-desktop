# -*- coding: utf-8 -*-
"""Milestone F/Golden Path 离线集成测试（GPT 裁定 A 的"一条离线集成测试"）

单条测试验证完整 A/E/F 链路可复现闭环（offline，0 API / 0 硬件）：
  自然语言 → Planner(replay) → Task → WAITING_CONFIRMATION → reminder 落盘
  → 到期触发 → SYSTEM 通知任务 → delivered → 重启后不重复。

复用 validation/golden_path_offline.py 的 GoldenPath 编排（非手补 Step）。
验收：不手改 JSON；到期前不触发；到期后触发一次；重启不重复；
voice_owner<=1；所有 Task 唯一终态。
"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "validation"))

import pytest

from golden_path_offline import GoldenPath


def test_golden_path_offline_single_run():
    res = GoldenPath(window=3.0, rounds=1).run_once()
    assert res["succeeded"] is True
    assert res["voice_peak"] <= 1
    assert res["delivery"] == "delivered"


def test_golden_path_offline_10x():
    # GPT 验收：离线连续 10/10 成功
    gp = GoldenPath(window=3.0, rounds=10)
    for i in range(10):
        r = gp.run_once()
        assert r["succeeded"], f"run {i} failed"
        assert r["voice_peak"] <= 1
        assert r["delivery"] == "delivered"
