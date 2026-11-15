"""
artifacts.py — 版本化 Artifacts 导出（RC-2C）

职责：把一次运行的结果统一、版本化写到磁盘，供 Nightly / CI / dashboard 直接消费。

核心设计（manifest 作为入口，避免消费者扫描目录）：
    artifacts/
      <timestamp>/                 # 例 2026-08-01T01-23-45
        manifest.json              # 入口：version/timestamp/元数据/files 清单
        run.json                   # 完整 run 报告
        snapshot.json              # T2 snapshot（原始聚合）
        invariants.json            # T3 invariant 结果

消费者（CI/Nightly/dashboard）只需读 manifest.json 即可定位全部文件，无需猜目录结构。
以后可平滑扩展 artifacts/latest 或 index.json——不改变本模块接口。

本模块：
  - 纯写入，无业务逻辑，无 telemetry 依赖（只接受已算好的 dict）。
  - 幂等：每次 write_run() 生成独立时间戳目录，不覆盖历史（Nightly/CI 连续跑不互覆）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Dict, List, Optional


ARTIFACT_VERSION = 1

# 固定输出文件名（manifest.files 引用这些）
RUN_FILENAME = "run.json"
SNAPSHOT_FILENAME = "snapshot.json"
INVARIANTS_FILENAME = "invariants.json"


def _timestamp() -> str:
    """目录名用的紧凑时间戳（本地时间，秒级，可排序）。"""
    return datetime.now().strftime("%Y-%m-%dT%H-%M-%S")


def _write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def write_run(
    *,
    run: dict,
    snapshot: dict,
    invariants: dict,
    artifacts_dir: str = "artifacts",
    timestamp: Optional[str] = None,
    extra_meta: Optional[Dict] = None,
) -> str:
    """写入一次运行的全部 artifacts，返回生成的目录绝对路径。

    参数：
      run        : 完整 run 报告 dict（含 lifecycle/invariant_summary/known_platform_gaps 等）
      snapshot   : T2 Collector.snapshot() 原始聚合 dict
      invariants : T3 InvariantEngine.evaluate() 结果 dict（{name: {status, details}}）
      artifacts_dir : artifacts 根目录（相对 cwd 或绝对路径）
      timestamp     : 目录时间戳（默认自动取当前时间；测试可注入固定值保证可复现）
      extra_meta    : 额外元数据合并进 manifest（如 seed/turns/duration_sec/scenario）

    返回目录绝对路径。
    """
    ts = timestamp or _timestamp()
    out_dir = os.path.join(artifacts_dir, ts)
    os.makedirs(out_dir, exist_ok=True)

    run_path = os.path.join(out_dir, RUN_FILENAME)
    snap_path = os.path.join(out_dir, SNAPSHOT_FILENAME)
    inv_path = os.path.join(out_dir, INVARIANTS_FILENAME)

    _write_json(run_path, run)
    _write_json(snap_path, snapshot)
    _write_json(inv_path, invariants)

    # manifest：入口文件。files 用 basename（相对该目录），消费者据此拼完整路径
    manifest: dict = {
        "version": ARTIFACT_VERSION,
        "timestamp": ts,
        "files": {
            "run": RUN_FILENAME,
            "snapshot": SNAPSHOT_FILENAME,
            "invariants": INVARIANTS_FILENAME,
        },
    }
    if extra_meta:
        manifest.update(extra_meta)

    _write_json(os.path.join(out_dir, "manifest.json"), manifest)

    return os.path.abspath(out_dir)


def latest_dir(artifacts_dir: str = "artifacts") -> Optional[str]:
    """返回最新一次运行（时间戳最大的子目录）的绝对路径；无则 None。

    按目录名字典序即时间序（%Y-%m-%dT%H-%M-%S 可排序）。供 dashboard / CI 定位最新结果。
    """
    if not os.path.isdir(artifacts_dir):
        return None
    dirs = [d for d in os.listdir(artifacts_dir)
            if os.path.isdir(os.path.join(artifacts_dir, d))]
    if not dirs:
        return None
    return os.path.abspath(os.path.join(artifacts_dir, sorted(dirs)[-1]))


def load_manifest(dir_path: str) -> Optional[dict]:
    """读指定运行目录的 manifest.json；不存在或损坏返回 None。"""
    p = os.path.join(dir_path, "manifest.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
