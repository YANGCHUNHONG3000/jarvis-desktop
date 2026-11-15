"""
brain/reminder_trigger.py — § ReminderTrigger（Milestone F 到期触发编排）

GPT 裁定：F 的核心不是"时间解析 + poll 查询"，而是
「持久化 deadline + crash-safe claim + 确定性任务 ID + 成功交付后确认」。

职责（依赖倒置，不硬编码进 Scheduler）：
  ReminderTrigger.tick(now) 由 heartbeat 在 scheduler.poll() 前调用：
    1. query 并 claim 到期 reminder（claim 幂等，确定性 notification_task_id）
    2. 为每个 claim 到的 reminder 构造一个【内部通知任务】（绕过 Planner）
    3. 经 DeliverySink 提交到 Scheduler
    4. 通知任务只负责产出待播文本；收到对应 PLAYBACK_DONE 后才
       complete_delivery(success=True) → delivered

关键约束（GPT）：
  - Scheduler 不认识 reminders.json，不 import reminder 工具（依赖倒置，本文件是桥）
  - 通知路径【不调用 DeepSeek】：NotificationPlanner 直接产出提醒文本，
    不把提醒文本当 user_input 送 LLM（避免被再解析成 set_reminder 递归创建）
  - 不抢占当前 Voice：通知任务提交后由 Scheduler 正常排队取下一个 Voice Lease
  - 确定性 notification_task_id → 重启后 queued 未完成 → 重新提交同 id 去重

不动 Runtime / Controller / audio。Scheduler 零改动。
"""
import time

from brain.planner import Step, NextAction
from brain.task import Task, TaskEventType
from utils.logger import get_logger

logger = get_logger("reminder_trigger")


class NotificationPlanner:
    """最小 Planner：提醒通知【不经过 LLM】。

    plan() 返回空步骤（不需要工具）；finish_message() 直接返回提醒文本。
    这样通知只走 Task 的 RESPOND → Renderer/TTS 链路，绝不触发 set_reminder 递归。
    """

    def __init__(self, text: str):
        self._text = text

    def plan(self, user_input, history, tools_desc) -> list:
        return []

    def observe(self, step, result):
        return NextAction.FINISH, None

    def finish_message(self, steps, history=None) -> str:
        return self._text

    def reset(self, *a, **k):   # provider 兼容占位
        pass


class ReminderTrigger:
    """到期提醒 → 通知任务的编排器（依赖倒置：不 import 进 Scheduler）。

    Args:
        store: Reminder 实例（读 due_reminders / claim_for_delivery /
               complete_delivery）
        sink: DeliverySink，提交通知任务 + 回传终态。默认 SchedulerDeliverySink。
    """

    def __init__(self, store, sink=None):
        self._store = store
        self._sink = sink or SchedulerDeliverySink()

    def tick(self, now: float) -> int:
        """处理一批到期提醒。返回本条 tick 提交的通知任务数。

        幂等/去重：due_reminders 只返回未 delivered 的 pending；
        claim_for_delivery 对已 queued 返回 None（不重复提交）。
        """
        due = self._store.due_reminders(now)
        n = 0
        for it in due:
            rid = it["id"]
            tid = self._store.claim_for_delivery(rid, now)
            if tid is None:
                continue           # delivered 终态，不再 claim
            if self._sink.is_inflight(tid):
                continue           # 已在途（本 tick 或上次提交通道未终态）→ 去重
            # 提交通知任务；sink 回调 complete_delivery
            self._sink.submit(self, rid, tid, it["text"])
            n += 1
        return n

    # ── 由 DeliverySink 在通知任务终态回调 ──
    def on_delivery_finished(self, reminder_id: str, success: bool):
        self._store.complete_delivery(reminder_id, success)


class SchedulerDeliverySink:
    """适配 TaskScheduler：提交内部通知任务 + 监听终态。

    GPT：通知任务应绕过 Planner（Task kind=REMINDER_NOTIFICATION），
    不能把提醒文本当 user_input 送 LLM。

    实现：不修改 Scheduler 内部（不强塞共用 planner 槽位——那会在 lazy
    task 创建时被还原，导致提醒又被真实 planner 解析成 set_reminder）。
    改为 sink 自己构造并驱动一个【内部通知 Task】（NotificationPlanner，
    零 LLM 调用），复用现有 Task/TaskEvent → RESPOND 播放链路，
    终态直接回传 complete_delivery。
    """

    def __init__(self, scheduler=None, render_cb=None):
        self._scheduler = scheduler      # 可选：仅用于 voice 协调，非必需
        self._tasks = {}                 # notification_task_id -> Task 句柄
        # render_cb(task_id, text)：通知文本产出回调（→ 待播队列）。
        self._render_cb = render_cb
        # task 已产出文本但尚未收到真实扬声器 PLAYBACK_DONE。
        self._awaiting_playback = {}     # task_id -> (trigger, reminder_id)

    def is_inflight(self, task_id: str) -> bool:
        return task_id in self._tasks or task_id in self._awaiting_playback

    def submit(self, trigger: ReminderTrigger, reminder_id: str,
               task_id: str, text: str):
        """构造并启动一个内部提醒通知任务（不调 LLM，不抢 Voice）。"""
        from brain.task import Task
        from brain.executor import Executor
        planner = NotificationPlanner(text)
        task = Task(user_input=text, planner=planner, executor=Executor())
        self._tasks[task_id] = (reminder_id, task, False)   # (rid, task, done)
        return task_id

    def poll_completions(self, trigger: ReminderTrigger) -> list[str]:
        """驱动所有在途通知 Task，终态回传 delivery 状态。

        Task 首个 step() 即完成：NotificationPlanner.plan 返回 []，
        finish_message 直接产出提醒文本 → FINISH。无 LLM。
        FINISH 只代表“文本已准备好”，不代表用户已经听到；delivery 保持 queued，
        直到 complete_playback(task_id, True) 收到扬声器 PLAYBACK_DONE。
        """
        done_ids = []
        for task_id, (rid, task, finished) in list(self._tasks.items()):
            if finished:
                continue
            event = task.step()
            terminated = task.done
            self._tasks[task_id] = (rid, task, terminated)
            if terminated:
                # 产出提醒文本（若 FINISH/RESPOND 带 text），但此时绝不标 delivered。
                ev_text = getattr(event, "text", "") or ""
                self._tasks.pop(task_id, None)
                if not ev_text or self._render_cb is None:
                    trigger.on_delivery_finished(rid, False)
                    done_ids.append(rid)
                    continue
                try:
                    self._render_cb(task_id, ev_text)
                except Exception as _e:
                    logger.warning(f"[trigger] render_cb failed: {_e}")
                    trigger.on_delivery_finished(rid, False)
                    done_ids.append(rid)
                    continue
                self._awaiting_playback[task_id] = (trigger, rid)
        return done_ids

    def complete_playback(self, task_id: str, success: bool) -> bool:
        """以真实播放终态确认提醒交付；未知/重复事件幂等忽略。"""
        # Keep the task visible as inflight until the durable delivery update
        # finishes. PLAYBACK_DONE runs on the player monitor thread while the
        # main loop keeps ticking reminders. Popping first creates a window in
        # which the store still says ``queued`` but is_inflight() says false,
        # causing the same notification to be submitted and spoken again.
        pending = self._awaiting_playback.get(task_id)
        if pending is None:
            return False
        trigger, reminder_id = pending
        trigger.on_delivery_finished(reminder_id, success)
        self._awaiting_playback.pop(task_id, None)
        return True
