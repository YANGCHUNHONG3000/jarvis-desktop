"""
invariants.py — Telemetry Invariant Engine（T3，Telemetry 栈最后一层）

数据流：
    Business → Collector(T2) → snapshot → Invariant Engine(T3) → Report/RC/Nightly

架构原则（D-005 / D-006）：
  - 完全**不依赖业务对象**（不知道 Controller/TTS/Brain 是什么）。
  - 只接受 snapshot: dict（T2 的 TelemetryCollector.snapshot() 输出）。
  - 每个 Invariant 是**纯函数**：snapshot → status result。
  - 统一状态：PASS / WARN / FAIL（不是布尔值），便于 Nightly 聚合统计。

不变量集：
  - conversation_balance : started == completed + failed
  - tts_balance           : started == done + failed
  - controller_idle       : final_state == "listening"（或无明显卡死）
  - unexpected_events     : 异常事件（unexpected_state / unknown_category 等）视为 WARN 而非 FAIL
"""
from __future__ import annotations

from typing import Any, Dict, List


# ── 状态码 ──
PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"


def _num(d: Dict[str, Any], key: str) -> int:
    """安全取数（snapshot 单个字段不一定都有值）。"""
    return int(d.get(key, 0)) if isinstance(d, dict) else 0


# ── 纯函数：每个 invariant 只吃 snapshot，产出 status + details ──

def check_conversation_balance(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """conversation_closed: started == completed + failed。"""
    conv = snapshot.get("conversation", {}) or {}
    started = _num(conv, "started")
    completed = _num(conv, "completed")
    failed = _num(conv, "failed")
    closed = (started == completed + failed)
    return {
        "status": PASS if closed else FAIL,
        "details": f"started={started} completed={completed} failed={failed}",
    }


def check_tts_balance(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """tts_balanced: started == done + failed。"""
    tts = snapshot.get("tts", {}) or {}
    started = _num(tts, "started")
    done = _num(tts, "done")
    failed = _num(tts, "failed")
    balanced = (started == done + failed)
    return {
        "status": PASS if balanced else FAIL,
        "details": f"started={started} done={done} failed={failed}",
    }


def check_controller_idle(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """controller_idle: final_state == listening/idle。"""
    ctrl = snapshot.get("controller", {}) or {}
    final_state = ctrl.get("final_state", "unknown")
    idle = final_state in ("listening", "idle")
    # 若连续发生 recovery，即使 final listening 也可能 WARN
    recoveries = _num(ctrl, "recoveries")
    if idle and recoveries == 0:
        status = PASS
    elif idle and recoveries > 0:
        status = WARN
    else:
        status = FAIL
    return {
        "status": status,
        "details": f"final_state={final_state} recoveries={recoveries}",
    }


def check_unexpected_events(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """
    unexpected_events: 异常事件出现即 WARN（未必不可恢复，所以不轻易 FAIL）。

    监测：
      - controller.unexpected_state
      - controller.recoveries（频繁 recovery 提示潜在不稳定）
      - snapshot._summary.by_category 中出现未知 category（如 asr/memory 尚未被结构化）
    正常=0 → PASS；>0 → WARN。
    """
    ctrl = snapshot.get("controller", {}) or {}
    unexpected = _num(ctrl, "unexpected_state")
    recoveries = _num(ctrl, "recoveries")

    # 未知 category 探测：'_summary' 里没被 T2 结构化的 category
    summary = snapshot.get("_summary", {}) or {}
    known = {"conversation", "brain", "tts", "controller", "latency"}
    unknown = []
    for cat in (summary.get("by_category") or {}):
        if cat not in known:
            unknown.append(cat)

    anomalous = unexpected + recoveries + len(unknown)
    if anomalous == 0:
        status = PASS
        details = "no unexpected events"
    else:
        status = WARN
        bits = []
        if unexpected:
            bits.append(f"unexpected_state={unexpected}")
        if recoveries:
            bits.append(f"recoveries={recoveries}")
        if unknown:
            bits.append(f"unknown_categories={sorted(unknown)}")
        details = "; ".join(bits)
    return {"status": status, "details": details}


# ── 登记的全部 invariant（顺序稳定，供 evaluate / Report / Nightly 复用）──

ALL_INVARIANTS = [
    ("conversation_balance", check_conversation_balance),
    ("tts_balance", check_tts_balance),
    ("controller_idle", check_controller_idle),
    ("unexpected_events", check_unexpected_events),
]


class InvariantEngine:
    """
    聚合执行所有 invariant。只吃 snapshot: dict，产出统一结果。

    用法：
        engine = InvariantEngine()
        result = engine.evaluate(snapshot)
        # result = {
        #   "conversation_balance": {"status": "PASS", "details": "..."},
        #   "tts_balance":         {"status": "PASS", "details": "..."},
        #   "controller_idle":     {"status": "PASS", "details": "..."},
        #   "unexpected_events":   {"status": "PASS", "details": "..."},
        # }
    """

    def __init__(self, invariants: List = None) -> None:
        # 默认用 ALL_INVARIANTS；允许传入自定义子集（如 CI 只查核心 3 项）
        self._checks = invariants if invariants is not None else ALL_INVARIANTS

    def evaluate(self, snapshot: Dict[str, Any]) -> Dict[str, Any]:
        """对单个 snapshot 求值所有 invariant。返回 {name: {status, details}}。"""
        return {
            name: check(snapshot)
            for name, check in self._checks
        }

    def summary(self, snapshot: Dict[str, Any]) -> Dict[str, int]:
        """按状态统计（PASS/WARN/FAIL 计数），供 Nightly 聚合：PASS 15 / WARN 2 / FAIL 0。"""
        tally = {PASS: 0, WARN: 0, FAIL: 0}
        for res in self.evaluate(snapshot).values():
            status = res.get("status", FAIL)
            tally[status] = tally.get(status, 0) + 1
        return tally
