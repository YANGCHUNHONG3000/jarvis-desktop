#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/capture_preflight.py — RI-004 诊断工具：采集预检（独立，不改 Runtime）

GPT (RI-004 / 路径 A) 边界：
  - 只做诊断；不修改 audio/、不调 SV 阈值、不改变 Runtime 行为、不关闭 RI-004。
  - 不 import 或启动完整 Jarvis Runtime（不碰 audio/capture.py）。
  - 提供两模式：
      * fake（默认/测试）：合成帧喂同一统计逻辑，无真实硬件可跑。
      * live：真实 sounddevice InputStream 采集，输出设备/采样率/丢帧/overflow/RMS 等。
  - 输出固定 JSON schema，便于跨设备比较。

用法:
  python scripts/capture_preflight.py live    --device <idx> --duration 120 --save-wav out.wav
  python scripts/capture_preflight.py fake    # 合成流自检（返回 0 表示健康）
  python -m pytest tests/test_capture_preflight.py -q
"""
import argparse
import json
import math
import sys
import time

import numpy as np

# 刻意不 import audio/*；只允许 sounddevice(可选) + numpy。
try:
    import sounddevice as sd
except Exception:  # fake 模式不需要 sounddevice
    sd = None


# ── 固定 JSON schema 版本 ──
SCHEMA_VERSION = "capture-preflight-v1"

# 阈值（诊断用，可调，不改产品行为）
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_BLOCK = 1024
MAX_EXPECTED_CALLBACK_GAP_MS = 150.0   # 相邻 callback 间隔上限（防卡顿/丢帧）
CLIP_ABS = 0.99                         # |sample| >= 99% 满幅视为削波
NEAR_SILENCE_DB = -60.0                 # RMS(db) 低于视为接近静音（约 0.001 幅度）


def _db(x):
    # 兼容标量（float/int）与 ndarray（逐元素算 RMS/峰值用）
    if isinstance(x, np.ndarray):
        safe = np.maximum(np.abs(x), 1e-12)
        return 20.0 * np.log10(safe)
    return 20.0 * math.log10(max(abs(x), 1e-12))


def analyze_frames(frames: list[np.ndarray], sample_rate: int,
                   expected_frames_per_block: int,
                   callback_gaps_ms: list[float] | None = None,
                   statuses: list = None) -> dict:
    """对一组采集帧做统计（纯函数，fake/live 共用）。

    Args:
        frames: 每回调一帧 ndarray（int16）。
        sample_rate: 采样率。
        expected_frames_per_block: 每回调预期帧数（= block size）。
        callback_gaps_ms: 相邻回调时间间隔（ms），缺省 None 则视为均匀。
        statuses: 每个回调的 sounddevice status（含 input_overflow 标志）。

    Returns:
        固定 schema 字典（SCHEMA_VERSION）。
    """
    if frames is None or len(frames) == 0:
        return {
            "schema_version": SCHEMA_VERSION,
            "device": "fake", "samplerate": sample_rate,
            "channels": 0, "blocksize": expected_frames_per_block,
            "total_blocks": 0, "total_frames": 0, "expected_frames": 0,
            "dropped_frames": 0, "short_blocks": 0,
            "overflow_count": 0, "max_callback_gap_ms": 0.0,
            "rms_db": -120.0, "peak": 0.0, "clip_ratio": 0.0,
            "silence_ratio": 0.0, "pass": False,
            "issues": ["no frames"],
        }

    total_frames = sum(f.size for f in frames)
    n_blocks = len(frames)
    expected_total = expected_frames_per_block * n_blocks
    dropped_frames = max(0, expected_total - total_frames)
    short_blocks = sum(1 for f in frames if f.size < expected_frames_per_block)

    # overflow 计数：优先用 statuses，否则按短帧估算
    overflow_count = 0
    if statuses:
        for st in statuses:
            if st is not None and getattr(st, "input_overflow", False):
                overflow_count += 1
    else:
        overflow_count = short_blocks  # 兜底：短帧视为疑似丢帧

    # 拼接所有帧求统计
    all_data = np.concatenate(frames) if total_frames else np.zeros(0, dtype=np.float32)
    data = all_data.astype(np.float32) / 32768.0
    if data.size:
        rms = float(np.sqrt(np.mean(data ** 2)))
        rms_db = _db(rms)
        peak = float(np.max(np.abs(data))) if data.size else 0.0
        clip_ratio = float(np.mean(np.abs(data) >= CLIP_ABS))
        # 静音比例：按每块 RMS(db) 低于近静音阈值计
        block_rms_db = _db(rms_values_per_block(data, len(frames)))
        silence_ratio = float(np.mean(block_rms_db < NEAR_SILENCE_DB))
    else:
        rms_db, peak, clip_ratio, silence_ratio = -120.0, 0.0, 0.0, 1.0

    max_gap = max(callback_gaps_ms) if callback_gaps_ms else 0.0

    # 健康判定（诊断阈值，非产品策略）
    issues = []
    if overflow_count > 0:
        issues.append(f"overflow:{overflow_count}")
    if short_blocks > 0:
        issues.append(f"short_blocks:{short_blocks}")
    if dropped_frames > 0:
        issues.append(f"dropped_frames:{dropped_frames}")
    if max_gap > MAX_EXPECTED_CALLBACK_GAP_MS:
        issues.append(f"callback_gap:{max_gap:.0f}ms")
    if clip_ratio > 0.01:
        issues.append(f"clip:{clip_ratio:.3f}")
    if silence_ratio > 0.9:
        issues.append(f"silence:{silence_ratio:.2f}")
    if rms_db < -90:
        issues.append("near_silence")

    return {
        "schema_version": SCHEMA_VERSION,
        "device": "real" if statuses or callback_gaps_ms else "fake",
        "samplerate": sample_rate,
        "channels": 1,
        "blocksize": expected_frames_per_block,
        "total_blocks": n_blocks,
        "total_frames": total_frames,
        "expected_frames": expected_total,
        "dropped_frames": dropped_frames,
        "short_blocks": short_blocks,
        "overflow_count": overflow_count,
        "max_callback_gap_ms": round(max_gap, 1),
        "rms_db": round(rms_db, 1),
        "peak": round(peak, 4),
        "clip_ratio": round(clip_ratio, 4),
        "silence_ratio": round(silence_ratio, 4),
        "pass": len(issues) == 0 and total_frames > 0,
        "issues": issues,
    }


def rms_values_per_block(data: np.ndarray, n_blocks: int) -> np.ndarray:
    """把一维数据切成 n_blocks 段求每段 RMS（供静音比例统计）。"""
    if n_blocks <= 0 or data.size == 0:
        return np.zeros(0)
    chunk = data.size // n_blocks
    if chunk == 0:
        return np.abs(data)
    segs = data[: chunk * n_blocks].reshape(n_blocks, chunk)
    return np.sqrt(np.mean(segs ** 2, axis=1))


class _CallbackStats:
    """真实采集回调的收集器（不阻塞、只记录状态/时间）。"""
    def __init__(self, sample_rate: int, block: int):
        self.sample_rate = sample_rate
        self.block = block
        self.frames: list[np.ndarray] = []
        self.statuses: list = []
        self.gaps_ms: list[float] = []
        self._prev_t = None

    def __call__(self, indata, frames, time_info, status):
        self.frames.append(indata.copy())
        if status:
            self.statuses.append(status)
        now = time_info.currentTime * 1000.0
        if self._prev_t is not None:
            self.gaps_ms.append(now - self._prev_t)
        self._prev_t = now


def run_live(device: int | None, duration: float, save_wav: str | None) -> dict:
    """真实设备采集（RI-004：live 预检）。返回报告并可选写 WAV。"""
    if sd is None:
        return {"schema_version": SCHEMA_VERSION, "pass": False, "issues": ["sounddevice unavailable"]}

    dev = sd.query_devices(device if device is not None else sd.default.device[0])
    sr = int(dev["default_samplerate"]) or DEFAULT_SAMPLE_RATE
    block = DEFAULT_BLOCK
    coll = _CallbackStats(sr, block)

    def cb(indata, frames, tinfo, status):
        coll(indata, frames, tinfo, status)

    with sd.InputStream(device=device, samplerate=sr, blocksize=block,
                        channels=1, dtype="int16", callback=cb):
        t0 = time.time()
        while time.time() - t0 < duration:
            time.sleep(0.1)

    report = analyze_frames(coll.frames, sr, block, coll.gaps_ms, coll.statuses)
    report["device"] = dev["name"]
    if save_wav:
        _save_wav(save_wav, np.concatenate(coll.frames), sr)
        report["saved_wav"] = save_wav
    return report


def _save_wav(path: str, data: np.ndarray, sr: int) -> None:
    import wave
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.asarray(data, dtype=np.int16).tobytes())


def _synthetic_frames(n_blocks: int = 200, sr: int = 16000, block: int = 1024,
                      rng=None) -> list[np.ndarray]:
    """合成测试帧：200 块轻微噪声（模拟正常连续采集）。"""
    rng = rng or np.random.default_rng(0)
    return [rng.integers(-200, 200, size=block, dtype=np.int16) for _ in range(n_blocks)]


def run_fake_selfcheck() -> dict:
    """无需硬件的合成流自检：应得 PASS（健康基线）。"""
    frames = _synthetic_frames()
    report = analyze_frames(frames, 16000, 1024)
    return report


def main():
    ap = argparse.ArgumentParser(description="Capture preflight (RI-004, diagnostic)")
    ap.add_argument("mode", choices=["live", "fake"])
    ap.add_argument("--device", type=int, default=None)
    ap.add_argument("--duration", type=float, default=2.0)
    ap.add_argument("--save-wav", default=None)
    args = ap.parse_args()

    if args.mode == "fake":
        report = run_fake_selfcheck()
    else:
        report = run_live(args.device, args.duration, args.save_wav)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("RESULT:", "PASS" if report.get("pass") else "FAIL")
    return 0 if report.get("pass") else 1


if __name__ == "__main__":
    sys.exit(main())
