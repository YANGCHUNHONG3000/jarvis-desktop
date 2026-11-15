# -*- coding: utf-8 -*-
"""scripts/capture_preflight — fake stream 测试（GPT RI-004 验收）。

覆盖：正常连续输入→PASS；overflow 注入→FAIL；callback 间隔异常→FAIL；
      静音/削波/短帧可识别；JSON schema 固定；不启动完整 Jarvis；不依赖网络。
"""
import numpy as np
import pytest

from scripts.capture_preflight import (
    analyze_frames, run_fake_selfcheck, SCHEMA_VERSION,
)


class _St:
    """伪 sounddevice status（仅记录 overflow 标志）。"""
    def __init__(self, overflow=False):
        self.input_overflow = overflow


# ── 正常连续输入 → PASS ──
def test_normal_continuous_pass():
    frames = [np.random.default_rng(i).integers(-300, 300, size=1024, dtype=np.int16)
              for i in range(120)]
    report = analyze_frames(frames, 16000, 1024)
    assert report["pass"] is True
    assert report["overflow_count"] == 0
    assert report["total_blocks"] == 120
    assert report["issues"] == []


# ── fake selfcheck 健康 → PASS ──
def test_fake_selfcheck_pass():
    report = run_fake_selfcheck()
    assert report["pass"] is True
    assert report["schema_version"] == SCHEMA_VERSION


# ── overflow 注入 → FAIL ──
def test_overflow_injection_fail():
    frames = [np.random.default_rng(i).integers(-300, 300, size=1024, dtype=np.int16)
              for i in range(60)]
    statuses = [_St()] * 58 + [_St(overflow=True)] * 2
    report = analyze_frames(frames, 16000, 1024, statuses=statuses)
    assert report["overflow_count"] == 2
    assert report["pass"] is False
    assert any("overflow" in i for i in report["issues"])


# ── callback 间隔异常 → FAIL ──
def test_callback_gap_anomaly_fail():
    frames = [np.random.default_rng(i).integers(-300, 300, size=1024, dtype=np.int16)
              for i in range(60)]
    gaps = [10.0] * 58 + [500.0]          # 一个大间隔（> 150ms）
    report = analyze_frames(frames, 16000, 1024, callback_gaps_ms=gaps)
    assert report["max_callback_gap_ms"] == 500.0
    assert report["pass"] is False
    assert any("gap" in i for i in report["issues"])


# ── 静音可识别 ──
def test_silence_detected():
    frames = [np.zeros(1024, dtype=np.int16) for _ in range(60)]
    report = analyze_frames(frames, 16000, 1024)
    assert report["silence_ratio"] > 0.9
    assert report["pass"] is False
    assert any("silence" in i or "near_silence" in i for i in report["issues"])


# ── 削波可识别 ──
def test_clip_detected():
    frames = [np.full(1024, 32700, dtype=np.int16) for _ in range(60)]
    report = analyze_frames(frames, 16000, 1024)
    assert report["clip_ratio"] > 0.01
    assert report["pass"] is False
    assert any("clip" in i for i in report["issues"])


# ── 短帧可识别 ──
def test_short_blocks_detected():
    frames = [np.random.default_rng(i).integers(-300, 300, size=1024, dtype=np.int16)
              for i in range(60)]
    frames[10] = frames[10][:500]          # 一块短帧（丢帧）
    report = analyze_frames(frames, 16000, 1024)
    assert report["short_blocks"] >= 1
    assert report["dropped_frames"] > 0
    assert report["pass"] is False
    assert any("short" in i or "dropped" in i for i in report["issues"])


# ── 空输入 → FAIL + 稳定 schema ──
def test_empty_input_stable_schema():
    report = analyze_frames([], 16000, 1024)
    assert report["pass"] is False
    assert report["schema_version"] == SCHEMA_VERSION
    assert report["issues"] == ["no frames"]
    # 固定 key 集合
    expected_keys = {
        "schema_version", "device", "samplerate", "channels", "blocksize",
        "total_blocks", "total_frames", "expected_frames", "dropped_frames",
        "short_blocks", "overflow_count", "max_callback_gap_ms", "rms_db",
        "peak", "clip_ratio", "silence_ratio", "pass", "issues",
    }
    assert set(report.keys()) == expected_keys


# ── schema 固定（不同类型输入保持一致 key）──
def test_schema_stable_across_inputs():
    import json
    r_normal = analyze_frames(
        [np.random.default_rng(i).integers(-300, 300, size=1024, dtype=np.int16)
         for i in range(30)], 16000, 1024)
    r_empty = analyze_frames([], 16000, 1024)
    keys = set(r_normal.keys())
    assert set(r_empty.keys()) == keys
    # 均可 JSON 序列化（无 ndarray 残留）
    json.dumps(r_normal)
    json.dumps(r_empty)
