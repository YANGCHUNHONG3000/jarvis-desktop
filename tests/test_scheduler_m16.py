# -*- coding: utf-8 -*-
"""M16 Agent Scheduler 验收测试（RFC-017，四组场景 + 硬指标）。

分层：
  - 单元层：直接测 7 态状态机 + VoiceLease（不依赖真实 Task step）。
  - 集成层：BrainDispatcher + DeterministicProvider 真实走通单任务链。

硬指标（GPT 裁定）：
  - TaskStarted == TaskSucceeded + TaskFailed + TaskCancelled
  - 同一 task_id 只能进入一次终态
  - 任意时刻 voice_owner_count <= 1
  - 所有 TaskEvent 顺序合法
  - 异常后队列仍可接受下一任务
  - 测试结束 Controller == LISTENING（等价：无残余 voice lease / active task）

不动 Runtime Core / audio / controller / planner / executor 内部。
"""
import pytest

from brain.scheduler import (
    TaskScheduler, TaskStatus, TaskMode, TaskPriority, VoiceLease,
    BrainDispatcher, _VALID_TRANSITIONS,
)
from llm.deterministic import DeterministicProvider


# ───────────────────────── 单元层：状态机 ─────────────────────────

class TestStateMachine:
    def test_valid_transition_creat_to_queued(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()
        assert s._transition(st, TaskStatus.QUEUED) is True
        assert st.status == TaskStatus.QUEUED

    def test_illegal_transition_rejected(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()  # CREATED
        # CREATED 不能直接跳 RUNNING（合法集里没有）
        assert s._transition(st, TaskStatus.RUNNING) is False
        assert st.status == TaskStatus.CREATED

    def test_terminal_state_is_final(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()
        s._transition(st, TaskStatus.QUEUED)
        s._transition(st, TaskStatus.RUNNING)
        assert s._transition(st, TaskStatus.SUCCEEDED) is True
        # 终态后非法转换被拒
        assert s._transition(st, TaskStatus.RUNNING) is False
        assert s._transition(st, TaskStatus.CANCELLED) is False
        assert st.status == TaskStatus.SUCCEEDED

    def test_unique_terminal_once(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()
        for stt in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            s._transition(st, stt)
        s._transition(st, TaskStatus.FAILED)
        # 再转终态被拒
        assert s._transition(st, TaskStatus.SUCCEEDED) is False
        assert st.status == TaskStatus.FAILED

    def test_cancel_paths(self):
        s = TaskScheduler(provider=DeterministicProvider())
        # QUEUED -> CANCELLED
        st = s._make_test_task()
        s._transition(st, TaskStatus.QUEUED)
        assert s._transition(st, TaskStatus.CANCELLED) is True


class TestVoiceLease:
    def test_single_owner(self):
        lease = VoiceLease()
        assert lease.acquire("a") is True
        assert lease.is_held
        # 已被 a 占，b 无法获取
        assert lease.acquire("b") is False
        assert lease.owner == "a"
        # a 自己重复 acquire 幂等
        assert lease.acquire("a") is True
        # 释放
        assert lease.release("b") is False  # 非 owner 释放失败
        assert lease.release("a") is True
        assert not lease.is_held

    def test_voice_owner_count_machine(self):
        s = TaskScheduler(provider=DeterministicProvider())
        assert s.voice_owner_count == 0
        st = s._make_test_task()
        s._transition(st, TaskStatus.QUEUED)
        s._promote_to_voice(st)
        assert s.voice_owner_count == 1
        # 释放后归零
        s._voice_lease.release_if_held(st.id)
        assert s.voice_owner_count == 0


# ───────────────────────── 集成层：真实走通 ─────────────────────────

class TestSchedulerIntegration:
    def test_single_task_succeeds(self):
        bd = BrainDispatcher(provider=DeterministicProvider())
        tid = bd.submit("查天气", conversation_id="c1")
        assert tid
        # 轮询直到终态（Deterministic 立即 finish，1-2 轮足够）
        events = []
        for _ in range(10):
            evs = bd.poll()
            events.extend(evs)
            if events and bd.scheduler._done:
                break
        done = [st for st in bd.scheduler._done if st.id == tid]
        if not done:
            # 可能还在 pending/active，再空转几轮
            for _ in range(20):
                bd.poll()
            done = [st for st in bd.scheduler._done if st.id == tid]
        assert done, f"task {tid} not terminal; status={bd.scheduler._find_task(tid).status}"
        assert done[0].status == TaskStatus.SUCCEEDED

    def test_hard_metric_started_equals_terminal_sum(self):
        bd = BrainDispatcher(provider=DeterministicProvider())
        ids = [bd.submit(f"任务{i}", conversation_id="c1") for i in range(3)]
        # 全部驱动到终态
        for _ in range(60):
            bd.poll()
            done_all = all(
                bd.scheduler._find_task(t).status.is_terminal for t in ids
            )
            if done_all:
                break
        counts = bd.scheduler.terminal_counts()
        started = len(ids)
        terminated = sum(counts.values())
        assert started == terminated, f"started={started} terminated={terminated} counts={counts}"
        # voice_owner_count 终态后归零
        assert bd.scheduler.voice_owner_count == 0

    def test_queue_still_accepts_after_terminal(self):
        s = TaskScheduler(provider=DeterministicProvider())
        t1 = s.submit("a", conversation_id="c")
        # 驱动 t1 完成
        for _ in range(40):
            s.poll()
            if s._find_task(t1).status.is_terminal:
                break
        # 终态后还能接受新任务
        t2 = s.submit("b", conversation_id="c")
        assert t2 != t1
        assert s._find_task(t2).status in (TaskStatus.QUEUED, TaskStatus.RUNNING)


# ───────────────────────── 场景4：确认与取消 ─────────────────────────

class TestConfirmCancel:
    def test_cancel_queued_releases_and_continues(self):
        s = TaskScheduler(provider=DeterministicProvider())
        # 构造两个 queued 任务（不 promote，手动排队验证 cancel）
        a = s._make_test_task()
        b = s._make_test_task()
        s._transition(a, TaskStatus.QUEUED)
        s._transition(b, TaskStatus.QUEUED)
        s._pending = [a, b]
        s.cancel(a.id)
        assert a.status == TaskStatus.CANCELLED
        assert a not in s._pending
        # cancel queued 后自动 promote 下一个（b 进 Voice）
        assert b not in s._pending
        assert s._active_voice is b
        assert s.voice_owner_count == 1

    def test_resolve_confirmation_allowed_resumes(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()
        s._transition(st, TaskStatus.QUEUED)
        s._promote_to_voice(st)
        # 模拟进入确认等待：RUNNING -> WAITING_CONFIRMATION，释放 lease
        s._transition(st, TaskStatus.WAITING_CONFIRMATION)
        s._voice_lease.release(st.id)
        assert st.status == TaskStatus.WAITING_CONFIRMATION
        assert s.voice_owner_count == 0
        # 允许 → 恢复 RUNNING + 重新持 lease
        s.resolve_confirmation(st.id, allowed=True)
        assert st.status == TaskStatus.RUNNING
        assert s.voice_owner_count == 1

    def test_resolve_confirmation_denied_cancels(self):
        s = TaskScheduler(provider=DeterministicProvider())
        st = s._make_test_task()
        s._transition(st, TaskStatus.QUEUED)
        s._promote_to_voice(st)
        s._transition(st, TaskStatus.WAITING_CONFIRMATION)
        s._voice_lease.release(st.id)
        s.resolve_confirmation(st.id, allowed=False)
        assert st.status == TaskStatus.CANCELLED
        assert st in s._done
        assert s.voice_owner_count == 0


# ───────────────────────── 场景3：两 Voice 不重叠 ─────────────────────────

class TestTwoVoice:
    def test_second_voice_queued_until_first_done(self):
        s = TaskScheduler(provider=DeterministicProvider())
        a = s.submit("A", conversation_id="c")
        # A 立即进 voice（lease 空闲）
        assert s.voice_owner_count == 1
        assert s._active_voice is not None
        # B 提交时 lease 被占 → QUEUED，不重叠
        b = s.submit("B", conversation_id="c")
        assert s.voice_owner_count == 1  # 仍只有 1
        assert s._find_task(b).status == TaskStatus.QUEUED
        assert s._active_voice.id == a
        # 驱动 A 完成 → B 才被 promote
        for _ in range(40):
            s.poll()
            if s._find_task(a).status.is_terminal:
                break
        assert s._find_task(a).status == TaskStatus.SUCCEEDED
        assert s._active_voice.id == b
        assert s.voice_owner_count == 1

    def test_voice_owner_never_exceeds_one(self):
        s = TaskScheduler(provider=DeterministicProvider())
        ids = [s.submit(f"t{i}", conversation_id="c") for i in range(5)]
        peak = 0
        for _ in range(80):
            s.poll()
            peak = max(peak, s.voice_owner_count)
            if all(s._find_task(t).status.is_terminal for t in ids):
                break
        assert peak <= 1, f"voice owner exceeded 1: peak={peak}"


# ───────────────────────── 场景2：Voice + Background ─────────────────────────

class TestVoiceBackground:
    def test_high_preempt_demotes_voice_to_bg(self):
        s = TaskScheduler(provider=DeterministicProvider())
        a = s.submit("A", conversation_id="c")
        assert s._active_voice is not None and s._active_voice.id == a
        # HIGH 打断 → B 抢 voice，A 降 BG
        b = s.submit("B", conversation_id="c", priority=TaskPriority.HIGH)
        assert s._active_voice.id == b
        assert s.voice_owner_count == 1  # 仍是单 owner
        # A 应在 bg 列表且 mode=BACKGROUND
        fa = s._find_task(a)
        assert fa.mode == TaskMode.BACKGROUND
        assert fa in s._active_bg

    def test_bg_does_not_steal_voice_output(self):
        s = TaskScheduler(provider=DeterministicProvider())
        a = s.submit("A", conversation_id="c")
        assert s._active_voice is not None
        # 构造一个 bg 任务（HIGH 打断 A 得到的 bg 或手动入 bg）
        bg = s._make_test_task()
        s._transition(bg, TaskStatus.RUNNING)
        bg.mode = TaskMode.BACKGROUND
        s._active_bg.append(bg)
        # bg 存在时 voice_owner_count 仍由 voice lease 控制
        assert s.voice_owner_count == 1
        # poll 时 bg 不抢占 active_voice
        s.poll()
        assert s._active_voice is not None
        assert s.voice_owner_count == 1


# ───────────────────────── 异常恢复 ─────────────────────────

class TestExceptionRecovery:
    def test_step_exception_fails_task_and_queue_continues(self, monkeypatch):
        s = TaskScheduler(provider=DeterministicProvider())
        t1 = s.submit("will-fail", conversation_id="c")
        t2 = s.submit("ok", conversation_id="c")

        # 让第一个 task 的 step() 抛异常，其他正常
        def fake_create(user_input, planner, executor, tools_desc="", conversation_id="", history=None, confirm_queue=None):
            from brain.task import Task as _T
            t = _T(user_input, planner, executor, tools_desc=tools_desc, conversation_id=conversation_id,
                   confirm_queue=confirm_queue)
            if user_input == "will-fail":
                def boom():
                    raise RuntimeError("executor exploded")
                t.step = boom
            return t
        monkeypatch.setattr("brain.scheduler.Task", fake_create)

        # 驱动 poll：t1 抛异常 → FAILED；t2 仍可继续
        for _ in range(60):
            s.poll()
            all_term = all(
                s._find_task(t).status.is_terminal
                for t in (t1, t2) if s._find_task(t) is not None
            )
            if all_term:
                break
        assert s._find_task(t1).status == TaskStatus.FAILED
        # t2 最终 SUCCEEDED（队列未被异常卡死）
        for _ in range(40):
            s.poll()
            if s._find_task(t2).status.is_terminal:
                break
        assert s._find_task(t2).status == TaskStatus.SUCCEEDED
        assert s.voice_owner_count == 0
