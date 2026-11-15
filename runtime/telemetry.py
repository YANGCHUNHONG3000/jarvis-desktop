"""
telemetry.py — Event-based Telemetry Collector（T2）

公共基础设施：所有长稳测试 / RC / CI / Nightly 复用同一份数据源。

架构原则：
  - D-005：Telemetry 只观测，绝不改变业务状态机。
  - D-006：Telemetry 数据只单向下行
        Business → Collector.record() → raw events → snapshot() → Report
        **绝不允许反向**（Collector 不持有业务引用、不回调业务模块）。

设计（相对 T1 的 RCStats 手动计数器）：
  - 不是 pre-aggregated counter（conversation_started += 1），而是 **Event 流**。
  - Collector 只做四件事：record() / snapshot() / reset() / export_json()。
  - 不做 Invariant（留 T3）、不做 Report（现有 report 继续用）、不做生命周期（T1 的 LifecycleController 已独立）、不加业务逻辑。

扩展性：以后 Audio/ASR/WakeWord/AEC/Memory/MCP 都能作为新 category 加入，不会变成一千行 if-else。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class TelemetryEvent:
    """一条原始 telemetry 事件。category + event 是受控词表，payload 任意。"""
    category: str            # "conversation" | "brain" | "tts" | "controller" | "latency" | ...
    event: str               # "started" | "completed" | "failed" | "rwoa" | "rwoa_retry" | ...
    timestamp: float = 0.0   # time.monotonic()，record 时自动填充
    conversation_id: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)


class TelemetryCollector:
    """
    Event-based Collector。

    用法：
        tc = TelemetryCollector()
        tc.record("tts", "started", conversation_id=cid)
        tc.record("brain", "rwoa_retry")
        snap = tc.snapshot()        # 聚合后的 dict
        tc.export_json("report.json")

    thread-safety：内部用锁保护事件列表与时间戳基准。
    不 import 任何业务模块，无反向依赖（D-006）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: List[TelemetryEvent] = []
        self._epoch = time.monotonic()  # 相对时间基准，便于多进程对比

    # ── 唯一写入入口 ──
    def record(self, category: str, event: str, *,
               conversation_id: str = "", **payload: Any) -> None:
        """记录一条事件。category/event 为受控词表约定，payload 可选键值。"""
        ev = TelemetryEvent(
            category=category,
            event=event,
            timestamp=time.monotonic() - self._epoch,
            conversation_id=conversation_id,
            payload=dict(payload),
        )
        with self._lock:
            self._events.append(ev)

    # ── 只读聚合 ──
    def snapshot(self) -> Dict[str, Any]:
        """
        聚合原始事件到结构化快照（供 Invariant Engine / Report / Nightly 读取）。

        目前覆盖 RC-1 需要的五个类别。未知 category 不会报错——按 event 计数，
        保证向前兼容（未来 Audio/ASR/... 自动纳入 counts）。
        """
        with self._lock:
            events = list(self._events)

        # 各 category 按 event 计数
        counts: Dict[str, Dict[str, int]] = {}
        latency_ms: List[float] = []
        for ev in events:
            c = counts.setdefault(ev.category, {})
            c[ev.event] = c.get(ev.event, 0) + 1
            # latency 采集：
            #   显式 latency 事件（category="latency", payload.latency_ms）
            #   或 conversation/completed 事件携带 payload.latency_ms（按 completed turn 计）
            if "latency_ms" in ev.payload:
                latency_ms.append(float(ev.payload["latency_ms"]))

        snap: Dict[str, Any] = {}

        # Conversation
        conv = counts.get("conversation", {})
        snap["conversation"] = {
            "started": conv.get("started", 0),
            "completed": conv.get("completed", 0),
            "failed": conv.get("failed", 0),
        }

        # Brain
        brain = counts.get("brain", {})
        snap["brain"] = {
            "requests": conv.get("completed", 0) + conv.get("failed", 0),
            "rwoa": brain.get("rwoa", 0),
            "retry_success": brain.get("rwoa_retry_success", 0),
            "retry_fail": brain.get("rwoa_retry_fail", 0),
        }

        # TTS
        tts = counts.get("tts", {})
        snap["tts"] = {
            "started": tts.get("started", 0),
            "done": tts.get("done", 0),
            "failed": tts.get("failed", 0),
        }

        # Controller
        ctrl = counts.get("controller", {})
        snap["controller"] = {
            "recoveries": ctrl.get("recovery", 0),
            "unexpected_state": ctrl.get("unexpected_state", 0),
        }

        # Latency
        lat = sorted(latency_ms)
        n = len(lat)
        snap["latency_ms"] = {
            "avg": round(sum(lat) / n, 1) if n else 0.0,
            "p95": round(lat[int(n * 0.95) - 1], 1) if n else 0.0,
            "max": round(lat[-1], 1) if n else 0.0,
        }
        snap["latency_samples"] = n

        # 汇总（诊断用）
        snap["_summary"] = {
            "event_count": len(events),
            "by_category": {k: len(v) for k, v in counts.items()},
        }
        return snap

    # ── 清空 ──
    def reset(self) -> None:
        """清空事件与时间基准（新一轮测试前调用）。"""
        with self._lock:
            self._events = []
            self._epoch = time.monotonic()

    # ── JSON 导出 ──
    def export_json(self, path: str) -> None:
        """把 snapshot() 导出为 JSON 文件（utf-8, indent=2）。"""
        snap = self.snapshot()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False, indent=2)
        return snap
