"""
lifecycle.py — Telemetry 生命周期（RUNNING → DRAINING → FINISHED）

公共基础设施，供所有长稳测试 / RC / CI / Nightly 复用。
架构原则（D-005）：Telemetry 只观测系统，绝不改变业务状态机（Controller/TTS/Brain）。

职责：
  - 维护三阶段生命周期状态（LifecyclePhase）
  - 提供 Drain 协调器：达到时间/turn 上限后，等待系统自然空闲
  - 统计导出点：只有 FINISHED 阶段才允许导出 metrics / 计算 invariant

本模块不 import 任何业务模块（controller/brain/tts），只接收"观测回调"，
保持 D-005 的"观测不改行为"约束，也避免循环依赖。

用法（详见 class 文档）：
    lc = LifecycleController()
    lc.enter(LifecyclePhase.RUNNING)
    ...
    lc.request_drain(reason="time_limit")   # 或 enter(DRAINING)
    lc.wait_drained(checkers=[...], timeout=45.0)
    lc.enter(LifecyclePhase.FINISHED)
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional


class LifecyclePhase(str, enum.Enum):
    """生命周期阶段。FINISHED 是唯一合法的统计导出点。"""
    RUNNING = "RUNNING"
    DRAINING = "DRAINING"
    FINISHED = "FINISHED"

    def __str__(self) -> str:
        return self.value


# 一个 drain 判定条件：返回 (bool 是否满足, str 描述)
DrainCheck = Callable[[], "tuple[bool, str]"]


@dataclass
class LifecycleSnapshot:
    """三阶段各耗时（秒）+ 结束原因 + 是否超时。用于 report。"""
    running_sec: float = 0.0
    draining_sec: float = 0.0
    finished_sec: float = 0.0
    total_sec: float = 0.0
    drain_reason: str = ""
    drain_timed_out: bool = False

    def to_dict(self) -> dict:
        return {
            "phase": "FINISHED",
            "running_sec": round(self.running_sec, 2),
            "draining_sec": round(self.draining_sec, 2),
            "finished_sec": round(self.finished_sec, 2),
            "total_sec": round(self.total_sec, 2),
            "drain_reason": self.drain_reason,
            "drain_timed_out": self.drain_timed_out,
        }


class DrainingTimeout(Exception):
    """Drain 未在超时内完成。调用方可选择记录为 WARN（D-005：不改业务状态）。"""


class LifecycleController:
    """
    三阶段生命周期协调器。

    - RUNNING：系统在跑（正常注入 turn）
    - DRAINING：停止注入，等待系统自然空闲（仅观测，不改状态）
    - FINISHED：导出统计 / 计算 invariant（唯一统计点）

    thread-safety：DRAINING 阶段各 check 在调用线程（通常为主监控循环）顺序执行，
    不要求额外的锁——业务事件由调用方通过回调喂给 Collector。
    """

    def __init__(self) -> None:
        self._phase: LifecyclePhase = LifecyclePhase.RUNNING
        self._phase_start = time.time()
        self._starts = {p: 0.0 for p in LifecyclePhase}
        self._starts[LifecyclePhase.RUNNING] = self._phase_start
        self.snapshot = LifecycleSnapshot()

    # ── phase 状态 ──
    @property
    def phase(self) -> LifecyclePhase:
        return self._phase

    def enter(self, phase: LifecyclePhase, reason: str = "") -> None:
        """切换到指定阶段，记录耗时。"""
        now = time.time()
        if self._phase != phase:
            self._starts[self._phase] = now - self._phase_start
            self._phase = phase
            self._phase_start = now
        if phase == LifecyclePhase.DRAINING and reason:
            self.snapshot.drain_reason = reason

    # ── drain 判定 ──
    def is_drained(self, checkers: List[DrainCheck]) -> "tuple[bool, List[str]]":
        """并行评估所有 drain 条件。返回 (全满足?, 未满足描述列表)。"""
        pending: List[str] = []
        for check in checkers:
            ok, desc = check()
            if not ok:
                pending.append(desc)
        return (not pending, pending)

    def wait_drained(self, checkers: List[DrainCheck], timeout: float = 45.0,
                     interval: float = 0.5) -> None:
        """进入 DRAINING 后阻塞等待，直到所有条件满足或超时。

        - 超时抛 DrainingTimeout（调用方决定 WARN/记录，D-005：不改业务状态）。
        """
        if self._phase != LifecyclePhase.DRAINING:
            self.enter(LifecyclePhase.DRAINING)
        deadline = time.time() + timeout
        while time.time() < deadline:
            ok, pending = self.is_drained(checkers)
            if ok:
                return
            time.sleep(interval)
        self.snapshot.drain_timed_out = True
        raise DrainingTimeout(f"drain 超时 ({timeout}s): 未能满足 {pending}")

    # ── 收尾 ──
    def finalize(self, reason: str = "") -> LifecycleSnapshot:
        """进入 FINISHED 并冻结快照。此后的数据才被统计/报告读取。"""
        if self._phase != LifecyclePhase.FINISHED:
            self.enter(LifecyclePhase.FINISHED)
        now = time.time()
        for p in LifecyclePhase:
            if p == self._phase:
                self._starts[p] = now - self._phase_start
        snap = self.snapshot
        snap.running_sec = self._starts.get(LifecyclePhase.RUNNING, 0.0)
        snap.draining_sec = self._starts.get(LifecyclePhase.DRAINING, 0.0)
        snap.finished_sec = self._starts.get(LifecyclePhase.FINISHED, 0.0)
        snap.total_sec = snap.running_sec + snap.draining_sec + snap.finished_sec
        if reason:
            snap.drain_reason = reason
        return snap
