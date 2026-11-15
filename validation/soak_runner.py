"""
soak_runner.py — Telemetry Soak Runner（RC-2A）

Jarvis 稳定化验证平台的**第一个正式消费者**。

职责：只做编排（orchestration）。把一条长稳运行从头跑到尾：

    start
      ↓
    inject turns (Fake ASR: 直连 TextQueue，D-002 控制变量单一)
      ↓
    Lifecycle  (runtime/lifecycle.py   — T1, RUNNING→DRAINING→FINISHED)
      ↓
    Collector  (runtime/telemetry.py   — T2, 事件流 → snapshot)
      ↓
    Invariant  (runtime/invariants.py  — T3, pure functions → PASS/WARN/FAIL)
      ↓
    artifacts   (RC-2C 统一导出；见 RC-2C artifacts.py)

本模块：
  - **不知道** TTS / Brain / Controller 的内部实现（只通过 Dispatcher / Worker 接口驱动）。
  - **不修改**任何业务状态机（只观测，D-005；数据单向下行，D-006）。
  - **Fake ASR**：不起真实 Capture/ASR/SV，直接往 TextQueue 注入 RecognizedText——
    隔离 ASR transcribe hang（独立 Investigation，D-002），且不依赖音频硬件（CI 友好）。
  - **不做** scenario/prompt 池本身（由 validation/scenarios.py 提供，`--scenario` 选择）。

验收语义与 RC-1 一致（D-003，可 CLI 覆盖）：
  - Functional：无未恢复卡死 / 无线程退出 / 无 controller 卡 processing|speaking /
                 conversation 全部结束 / scheduler 无 backlog
  - Reliability：≥duration 秒 或 ≥turns 个 turn（先达者）
  - Invariants：T3 InvariantEngine（conversation_balance / tts_balance /
                controller_idle / unexpected_events）

用法：
    python validation/soak_runner.py --turns 8 --duration 30
    python validation/soak_runner.py --turns 100 --duration 1800   # 与 RC-1 同规格
    python validation/soak_runner.py --scenario math --turns 4    # 场景驱动（见 scenarios.py）
"""
from __future__ import annotations

import argparse
import json
import os
import queue as q
import random
import sys
import time
import traceback
from contextlib import ExitStack

from typing import List, Optional

# 保证以仓库根为 cwd 时能 import 到 runtime/* 与 utils/*
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.logger import get_logger
from utils.payloads import CancellationToken, RecognizedText
from utils.queues import TextQueue, SentenceQueue, PCMQueue
from runtime.control_dispatcher import ControlDispatcher
from runtime.lifecycle import LifecycleController, LifecyclePhase, DrainingTimeout
from runtime.telemetry import TelemetryCollector
from runtime.invariants import InvariantEngine
from controller import ConversationController
# 注意：audio.player 顶层 import sounddevice（需要系统 PortAudio）。
# 为避免 headless（no_player=True, CI smoke）时仍被迫加载 sounddevice 而失败，
# PCMPlayer 改为在使用处惰性 import（见下方 run_soak 内 no_player=False 分支）。
from utils.metrics import MetricsCollector
from brain.scheduler import BrainDispatcher
from validation.scenarios import resolve as resolve_scenario
from validation.artifacts import write_run as write_artifacts

logger = get_logger("soak")

# ── 验收默认值（env 可覆盖，便于短冒烟）──
DEFAULT_DURATION_SEC = int(os.environ.get("SOAK_MAX_SEC", 30 * 60))
DEFAULT_MAX_TURNS = int(os.environ.get("SOAK_MAX_TURNS", 100))
DEFAULT_STUCK_TIMEOUT_SEC = float(os.environ.get("SOAK_STUCK_TIMEOUT_SECONDS", 30.0))
DEFAULT_DRAIN_TIMEOUT_SEC = float(os.environ.get("SOAK_DRAIN_TIMEOUT_SEC", 45.0))
DEFAULT_TURNS = int(os.environ.get("SOAK_TURNS", 8))
DEFAULT_DURATION = int(os.environ.get("SOAK_DURATION", 20))
DEFAULT_SEED = 7

# ── 默认冒烟场景名（--scenario 可覆盖，可用集见 validation/scenarios.py）──
DEFAULT_SCENARIO = os.environ.get("SOAK_SCENARIO", "mixed")


class SoakTelemetry:
    """
    桥接层：把 Dispatcher 的 Control 事件转成 T2 事件流。

    这是"平台消费者"对 T2 Collector 的唯一写入入口。所有统计最终都来自
    collector.snapshot()；invariant 从 snapshot 计算（D-006 单向下行）。
    """

    def __init__(self, tc: TelemetryCollector) -> None:
        self.tc = tc

    # 注册为 ControlListener：TTS 生命周期事件 → record()
    def on_control_event(self, event, payload=None):
        ev = getattr(event, "value", event)
        if ev == "tts_started":
            self.tc.record("tts", "started")
        elif ev == "tts_done":
            self.tc.record("tts", "done")
        elif ev == "tts_failed":
            self.tc.record("tts", "failed")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Telemetry Soak Runner")
    ap.add_argument("--turns", type=int, default=DEFAULT_TURNS,
                    help="本轮实际注入的 turn 数（默认 8，冒烟）")
    ap.add_argument("--duration", type=int, default=DEFAULT_DURATION,
                    help="本轮最长运行秒数（默认 20，冒烟）")
    ap.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS,
                    help="验收 turn 上限（默认 100）")
    ap.add_argument("--stuck-timeout-seconds", type=float, default=DEFAULT_STUCK_TIMEOUT_SEC,
                    help="卡死恢复阈值（单调钟 elapsed 秒，默认 %(default)s）")
    ap.add_argument("--drain-timeout", type=float, default=DEFAULT_DRAIN_TIMEOUT_SEC,
                    help="drain 等待总超时秒数")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED,
                    help="随机种子（可复现 prompt 序列）")
    ap.add_argument("--no-player", action="store_true",
                    help="不起真实 Player（纯 headless 验证，CI 无输出设备时用）")
    ap.add_argument("--scenario", type=str, default=DEFAULT_SCENARIO,
                    help="场景名 (可用: small_talk/math/mixed/random；默认 %(default)s)")
    return ap.parse_args(argv)


def run_soak(
    scenario: str = DEFAULT_SCENARIO,
    turns: int = DEFAULT_TURNS,
    duration: int = DEFAULT_DURATION,
    max_turns: int = DEFAULT_MAX_TURNS,
    stuck_timeout_seconds: float = DEFAULT_STUCK_TIMEOUT_SEC,
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SEC,
    seed: int = DEFAULT_SEED,
    no_player: bool = False,
    llm_provider=None,   # 默认 None → Selection 默认路径（deepseek），RFC-010
    tts_provider=None,   # 默认 None → Selection 默认路径（volc），RFC-010
) -> int:
    """Run the validation composition, always closing its owned workers."""
    with ExitStack() as cleanup:
        return _run_soak(
            scenario, turns, duration, max_turns, stuck_timeout_seconds,
            drain_timeout, seed, no_player, llm_provider, tts_provider, cleanup,
        )


def _run_soak(
    scenario, turns, duration, max_turns, stuck_timeout_seconds,
    drain_timeout, seed, no_player, llm_provider, tts_provider, cleanup,
) -> int:
    """编排核心：Scenario → Lifecycle → Collector → Invariant → Artifacts。

    RFC-010: run_soak() is an extraction, not a redesign。不改变执行顺序、
    生命周期、drain、telemetry、artifact、invariant。只把 provider 实例化点
    暴露为 Python 参数（llm_provider/tts_provider），默认 None → 走现有
    Selection 默认路径，CLI 调用（main）行为 100% 不变。烟smoke组合发生在
    Python 调用层（validation/smoke.py），不在 CLI（那是 ARCH-010 Source）。
    """
    random.seed(seed)

    # 按 scenario 取 prompt 池（未知场景名 → 显式 KeyError，不静默退化）
    pool = resolve_scenario(scenario)

    logger.info("=" * 60)
    logger.info("RC-2A Soak Runner — Fake ASR, 场景驱动")
    logger.info(f"scenario={pool.name} ({len(pool.prompts)} prompts) | "
                f"turns={turns} duration={duration}s 验收: "
                f"≥{duration}s 或 ≥{max_turns} turn | player={'on' if not no_player else 'off'}")
    logger.info("=" * 60)

    cancel = CancellationToken()

    # ── 平台三件套（T1/T2/T3）──
    lifecycle = LifecycleController()          # T1
    tc = TelemetryCollector()                  # T2
    engine = InvariantEngine()                 # T3
    soak = SoakTelemetry(tc)                   # 消费者桥接层

    ctrl_dispatcher = ControlDispatcher()
    metrics = MetricsCollector()
    cleanup.callback(metrics.stop)
    metrics.start()

    controller = ConversationController(dispatcher=ctrl_dispatcher)
    ctrl_dispatcher.register(controller)
    ctrl_dispatcher.register(soak)   # 监听 TTS 生命周期事件 → Collector

    player = None
    headless = None
    if not no_player:
        from audio.player import PCMPlayer  # 惰性 import：仅真实播放（非 headless）才加载 sounddevice
        player = PCMPlayer(cancel_token=cancel)
        cleanup.callback(player.stop)
        player.start()
        ctrl_dispatcher.register(player)
    else:
        from validation.headless_pcm import HeadlessPCMConsumer
        headless = HeadlessPCMConsumer(ctrl_dispatcher, PCMQueue)
        cleanup.callback(headless.stop)
        ctrl_dispatcher.register(headless)
        headless.start()

    from tts.worker import TTSWorker
    tts = TTSWorker(cancel_token=cancel, controller=controller,
                    dispatcher=ctrl_dispatcher, provider=tts_provider)  # RFC-010 注入点（默认 None → Selection）
    cleanup.callback(tts.stop)
    cleanup.callback(controller.shutdown)
    tts.start()
    ctrl_dispatcher.register(tts)

    if player is not None:
        metrics.register_thread("tts", getattr(tts, "_thread", None))
        metrics.register_thread("player", getattr(player, "_thread", None))

    dispatcher = BrainDispatcher(provider=llm_provider)  # RFC-010 注入点（默认 None → Selection）

    controller.start_conversation()

    # ── Fake ASR 定时注入线程（直连 TextQueue，D-002 控制变量单一）──
    conv_id = "soak"

    def fake_injector():
        for i in range(turns):
            if cancel.cancelled:
                break
            time.sleep(2.0)  # 给前一条走完 TTS+EOS 的时间
            nxt = random.choice(pool.prompts)
            try:
                TextQueue.put_nowait(RecognizedText(
                    text=nxt, timestamp=time.time(), conversation_id=conv_id))
                logger.info(f"[soak][inject] #{i + 1}/{turns}: \"{nxt}\"")
            except q.Full:
                logger.warn("[soak] TextQueue full, skip")
        logger.info("[soak] 注入完成（等最后一条走完链路）")

    import threading as _th
    injector = _th.Thread(target=fake_injector, daemon=True)
    injector.start()

    # ── 运行态观测变量（统计全走 Collector，这里只放流程控制）──
    start_time = time.monotonic()
    turns_processed = 0
    turn_in_flight = False
    stuck_since = None          # 卡在非前进状态的 monotonic 起点（None=不在卡死态）
    prev_state = ""
    backlog_count = 0
    turn_start: Optional[float] = None
    drain_reason = ""

    def elapsed() -> float:
        return time.monotonic() - start_time

    try:
        while not cancel.cancelled:
            dur = elapsed()

            # 验收条件 → DRAINING
            if dur >= duration:
                drain_reason = f"time_limit ({dur:.0f}s >= {duration}s)"
                logger.info(f"[soak] 达时验收 → DRAINING: {dur:.0f}s")
                break
            if turns_processed >= max_turns:
                drain_reason = f"turn_limit ({turns_processed} >= {max_turns})"
                logger.info(f"[soak] 达量验收 → DRAINING: {turns_processed} turn")
                break
            # 全部注入完 + 无在途 + 链路空闲（TTS 收尾）→ 正常结束也走 drain
            snap = tc.snapshot()
            tts_ok = (snap["tts"]["started"] ==
                      snap["tts"]["done"] + snap["tts"]["failed"])
            if (injector.is_alive() is False and not turn_in_flight
                    and tts_ok
                    and TextQueue.qsize() == 0 and SentenceQueue.qsize() == 0
                    and (headless is None or headless.is_idle)
                    and not dispatcher.has_voice()
                    and controller.state.value == "listening"):
                drain_reason = "all_turns_completed"
                logger.info("[soak] 全部 turn 走完 → DRAINING")
                break

            cstate = controller.state.value
            if cstate != prev_state:
                logger.info(f"[soak][STATE] {prev_state} → {cstate} "
                            f"(sqsz={SentenceQueue.qsize()})")
                prev_state = cstate
                stuck_since = None
                if (cstate == "listening" and not dispatcher.has_voice()
                        and SentenceQueue.qsize() == 0):
                    turn_in_flight = False

            # 非法状态 → 观测（D-005：不写回，只 record）
            if cstate not in ("listening", "processing", "speaking",
                              "interrupting", "idle"):
                tc.record("controller", "unexpected_state", state=cstate)
                logger.warn(f"[soak] UNEXPECTED_STATE: {cstate}")

            # 卡死检测 → Recovery 观测点（monotonic elapsed，非轮数，MON-001/RFC-011）
            if cstate in ("speaking", "processing"):
                if stuck_since is None:
                    stuck_since = time.monotonic()
                stuck_elapsed = time.monotonic() - stuck_since
                if stuck_elapsed >= stuck_timeout_seconds:
                    tc.record("controller", "recovery", state=cstate,
                              stuck_elapsed_seconds=round(stuck_elapsed, 2))
                    logger.warn(f"[soak] RECOVERY: {cstate} 卡 {stuck_elapsed:.1f}s "
                                f"(≥{stuck_timeout_seconds:.0f}s) → force LISTENING")
                    controller.start_conversation()
                    stuck_since = None
            else:
                stuck_since = None

            # Brain poll（RWOA 保护）
            try:
                sentences = dispatcher.poll()
            except Exception as e:
                if e.__class__.__name__ == "ReasoningWithoutAnswerError":
                    tc.record("conversation", "failed", reason="rwoa")
                    tc.record("brain", "rwoa")
                    turn_in_flight = False
                    turn_start = None
                    logger.warn("[soak] RWOA-twice → conversation_failed, 恢复")
                    controller.start_conversation()
                else:
                    tc.record("controller", "unexpected_state", poll_error=str(e))
                    logger.error(f"[soak] poll 异常: {e}")
                time.sleep(0.05)
                continue

            if sentences:
                turns_processed += 1
                turn_in_flight = False
                tc.record("conversation", "completed")
                for s in sentences:
                    try:
                        SentenceQueue.put_nowait(s)
                        logger.info(f"[soak] ok turn#{turns_processed} → "
                                    f"SentenceQueue: \"{s.text[:20]}\"")
                    except q.Full:
                        logger.warn("[soak] SentenceQueue full")
                if turn_start is not None:
                    tc.record("latency", "completed",
                              conversation_id=conv_id,
                              latency_ms=(time.time() - turn_start) * 1000)
                    turn_start = None
                time.sleep(2.0)  # 给 TTS+EOS 时间
                continue

            # backlog 探测
            if dispatcher.has_voice() and not sentences:
                backlog_count += 1
                if backlog_count > 20:
                    tc.record("controller", "backlog")
                    backlog_count = 0
            else:
                backlog_count = 0

            # 从 TextQueue 取新输入提交给 Brain
            if controller.state.value in ("listening", "idle"):
                try:
                    text = TextQueue.get(timeout=0.1)
                    if controller.state.value == "listening":
                        controller.on_vad_timeout()
                    tc.record("conversation", "started")
                    turn_in_flight = True
                    turn_start = time.time()
                    dispatcher.submit(text.text, text.conversation_id)
                except q.Empty:
                    pass
            else:
                time.sleep(0.05)

    except KeyboardInterrupt:
        logger.info("\n[soak] ⛔ 手动中断")
        drain_reason = "manual_interrupt"

    # ── T1 DRAINING：停止注入，等待自然空闲（只观测，不改业务，D-005）──
    lifecycle.enter(LifecyclePhase.DRAINING, reason=drain_reason)
    logger.info(f"[soak] DRAINING: 停止注入，等待链路空闲 "
                f"(reason={drain_reason or 'unknown'})")

    def _check_drained() -> "tuple[bool, str]":
        snap = tc.snapshot()
        tts_ok = (snap["tts"]["started"] == snap["tts"]["done"] + snap["tts"]["failed"])
        if not tts_ok:
            return (False, f"tts unsettled (started={snap['tts']['started']} "
                           f"done={snap['tts']['done']} failed={snap['tts']['failed']})")
        if dispatcher.has_voice():
            return (False, "scheduler has_voice")
        if SentenceQueue.qsize() != 0:
            return (False, f"SentenceQueue nonempty ({SentenceQueue.qsize()})")
        if TextQueue.qsize() != 0:
            return (False, f"TextQueue nonempty ({TextQueue.qsize()})")
        if headless is not None and not headless.is_idle:
            return (False, "headless PCM consumer has unfinished output")
        if controller.state.value not in ("listening", "idle"):
            return (False, f"controller state={controller.state.value}")
        # conversation 必须全部闭合（started == completed + failed），否则说明泄漏
        snap = tc.snapshot()
        cs = snap.get("conversation", {}) or {}
        started = int(cs.get("started", 0))
        closed = int(cs.get("completed", 0)) + int(cs.get("failed", 0))
        if started != closed:
            return (False, f"conversation not closed (started={started} "
                           f"completed+failed={closed})")
        return (True, "drained")

    try:
        lifecycle.wait_drained([_check_drained],
                               timeout=drain_timeout, interval=0.3)
        logger.info("[soak] drain 完成：链路空闲")
    except DrainingTimeout as e:
        logger.warn(f"[soak] drain 超时（系统未空闲但验收结束）: {e}")
        lifecycle.snapshot.drain_timed_out = True

    # ── T1 FINISHED：冻结生命周期 —— 此后的统计 / invariant 才被读取 ──
    lifecycle.finalize(reason=drain_reason)

    # ── snapshot + invariant ──
    # 平台缺口：T2 snapshot() 不结构化 controller.final_state，但 T3 的
    # controller_idle 需要它。runner 作为消费者，在 FINISHED 后观测到终态，
    # 把它作为只读字段注入 snapshot 副本（D-005：观测不改业务；不改 T2 实现）。
    snapshot = tc.snapshot()
    final_state = controller.state.value
    snapshot.setdefault("controller", {})["final_state"] = final_state

    invariant_results = engine.evaluate(snapshot)
    invariant_summary = engine.summary(snapshot)

    # Freeze pre-shutdown lifecycle above; stop owned workers even if export fails.
    cleanup.close()
    output = {"mode": "native_player"}
    if headless is not None:
        output = {"mode": "headless_discard", **headless.snapshot()}
        output_ok = (
            not output["error"] and not output["thread_alive"]
            and not output["batch_open"] and output["queue_size"] == 0
            and output["rejected_terminals"] == 0
            and output["mismatched_chunks"] == 0
            and output["completed_batches"] == snapshot["tts"]["done"]
        )
        invariant_results["headless_output"] = {
            "status": "PASS" if output_ok else "FAIL",
            "details": (
                f"discarded_bytes={output['consumed_pcm_bytes']} "
                f"completed_batches={output['completed_batches']} "
                f"thread_alive={output['thread_alive']} error={output['error']!r}"
            ),
        }
        invariant_summary = {
            status: sum(r["status"] == status for r in invariant_results.values())
            for status in ("PASS", "WARN", "FAIL")
        }

    # 组装 run 报告（作为 run.json 内容；磁盘写入交给 artifacts 模块，RC-2C）
    report = {
        "kind": "soak_run",
        "version": "RC-2C",
        "scenario": scenario,
        "duration_sec": round(elapsed(), 1),
        "turns_injected": turns,
        "turns_processed": turns_processed,
        "lifecycle": lifecycle.snapshot.to_dict(),
        "snapshot": snapshot,
        "output": output,
        "invariants": {
            name: {"status": r["status"], "details": r["details"]}
            for name, r in invariant_results.items()
        },
        "invariant_summary": invariant_summary,
        "known_platform_gaps": [
            "brain.rwoa_retry_success/fail 暂为 0：retry 状态在 llm/deepseek 内部"
            "未事件化，snapshot 无法从事件流感知（未来补 brain 事件源）",
        ],
    }

    # ── RC-2C：版本化导出（run/snapshot/invariants/manifest → validation/artifacts/<ts>/）──
    _artifacts_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "artifacts")
    out_dir = write_artifacts(
        run=report,
        snapshot=snapshot,
        invariants={
            name: {"status": r["status"], "details": r["details"]}
            for name, r in invariant_results.items()
        },
        artifacts_dir=_artifacts_root,
        extra_meta={
            "scenario": scenario,
            "seed": seed,
            "turns_injected": turns,
            "turns_processed": turns_processed,
            "duration_sec": report["duration_sec"],
        },
    )
    logger.info(f"[soak] artifacts 已导出 → {out_dir}")

    # 终端摘要
    print("\n" + "=" * 50)
    print("RC-2 Soak 摘要")
    print(f"  duration      : {report['duration_sec']}s")
    print(f"  turns         : {turns_processed} processed / {turns} injected")
    print(f"  lifecycle     : {report['lifecycle']['phase']} "
          f"(reason={report['lifecycle']['drain_reason']})")
    print(f"  artifacts     : {out_dir}")
    print(f"  invariants    : {invariant_summary}")
    for name, r in invariant_results.items():
        print(f"    {name:22s} {r['status']:4s}  {r['details']}")
    print("=" * 50)

    logger.info("[soak] done")
    # 非零退出码供 CI 判定：任一 FAIL → 1
    return 1 if any(r["status"] == "FAIL"
                    for r in invariant_results.values()) else 0


def main(argv: Optional[List[str]] = None) -> int:
    """薄壳：parse args → run_soak(...)。

    RFC-010：CLI 只透传运行参数，**不**提供 provider 选择（那是 ARCH-010
    Configuration Source 的职责）。provider 两个参数不传（None → Selection 默认），
    因此 CLI 路径行为 100% 不变（deepseek/volc）。
    """
    args = parse_args(argv)
    return run_soak(
        scenario=args.scenario,
        turns=args.turns,
        duration=args.duration,
        max_turns=args.max_turns,
        stuck_timeout_seconds=args.stuck_timeout_seconds,
        drain_timeout=args.drain_timeout,
        seed=args.seed,
        no_player=args.no_player,
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
