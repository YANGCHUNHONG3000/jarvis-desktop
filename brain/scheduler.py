"""
brain/scheduler.py — § Task Scheduler (M16)

职责：
  1. 调度多个 Task，一次只有一个拥有 Voice 输出权
  2. 新输入 Queue → 后台执行 → 语音抢占式输出
  3. 非语音 Task 可后台运行

设计原则：
  - 不改 Runtime 一行代码（controller / planner / executor 全部不变）
  - TaskManager 是 Brain Worker 的上层封装，不是 Worker 的一部分
  - Voice 独占规则：一个 Task 拥有 Voice 时，其他 Task 输出排队

状态：
  [Pending Queue] → [Active (Voice)] → [Done]
                      │
                      └→ [Active (Background)]

使用方式：
    scheduler = TaskScheduler()
    scheduler.submit("帮我打开VSCode", conv_id="abc")
    scheduler.submit("查天气", conv_id="abc")

    # 单线程轮询：
    event = scheduler.poll()
    # event 可能来自 Active Voice Task、Background Task、或 None
"""
import time
import queue
from dataclasses import dataclass, field
from enum import Enum, auto
from uuid import uuid4

from utils.logger import get_logger
logger = get_logger("scheduler")

from brain.planner import Planner
from brain.executor import Executor
from brain.task import Task, TaskEventType, TaskEvent
from brain.renderer import ResponseRenderer
from utils.queue_manager import ConfirmationManager
from llm.factory import create_provider
from llm.selection import select_llm_provider
from config import SYSTEM_PROMPT


class TaskPriority(Enum):
    NORMAL = 0
    HIGH = 1       # 打断当前 Voice Task
    SYSTEM = 2     # 系统通知，强制抢占


class TaskStatus(Enum):
    """M16 权威调度状态机（RFC-017 /** RP-017-1）

    7 态 + 显式 Voice Lease。RUNNING 是唯一运行态；voice 归属由
    SchedulerTask.mode(VOICE/BACKGROUND) 表达，由全局 single VoiceLease 门控。
    合法转换见 _VALID_TRANSITIONS，非法转换被拒绝并记录。
    """
    CREATED = "created"          # 已创建，未入队
    QUEUED = "queued"            # 在调度队列中等待
    RUNNING = "running"          # 正在执行（voice 或 background，由 mode 区分）
    WAITING_CONFIRMATION = "waiting_confirmation"  # 等待用户确认，不持 voice lease
    SUCCEEDED = "succeeded"      # 完成（终态）
    FAILED = "failed"            # 失败（终态）
    CANCELLED = "cancelled"      # 取消（终态）

    @property
    def is_terminal(self) -> bool:
        return self in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED)


# M16 合法转换集（RFC-017）—— 其余一律拒绝
_VALID_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.CREATED: {TaskStatus.QUEUED, TaskStatus.CANCELLED},
    TaskStatus.QUEUED: {TaskStatus.RUNNING, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {TaskStatus.WAITING_CONFIRMATION,
                         TaskStatus.SUCCEEDED,
                         TaskStatus.FAILED,
                         TaskStatus.CANCELLED},
    TaskStatus.WAITING_CONFIRMATION: {TaskStatus.RUNNING, TaskStatus.CANCELLED},
    TaskStatus.SUCCEEDED: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.CANCELLED: set(),
}


class TaskMode(Enum):
    """运行模式：决定是否持有 Voice Lease。"""
    VOICE = "voice"
    BACKGROUND = "background"


class VoiceLease:
    """M16 显式 Voice 单占用租赁（RFC-017）。

    任意时刻最多一个 Task 持有。acquire 返回当前占用者（若有）；
    release 校验占用者身份再释放。
    """
    def __init__(self):
        self._owner: str | None = None   # SchedulerTask.id

    @property
    def owner(self) -> str | None:
        return self._owner

    @property
    def is_held(self) -> bool:
        return self._owner is not None

    def acquire(self, task_id: str, current_owner: str | None = None) -> bool:
        """尝试获取。若已被占用则返回 False（调用方应等待）。"""
        if self._owner is not None and self._owner != task_id:
            return False
        self._owner = task_id
        return True

    def release(self, task_id: str) -> bool:
        """释放。仅当 task_id 是当前占用者时成功。"""
        if self._owner == task_id:
            self._owner = None
            return True
        return False

    def release_if_held(self, task_id: str) -> None:
        """无条件释放该 task 持有的 lease（用于取消/异常终态）。"""
        if self._owner == task_id:
            self._owner = None


@dataclass
class SchedulerTask:
    """Scheduler 内部的任务包装（M16 状态机 + Voice 模式）"""
    id: str = field(default_factory=lambda: f"st-{uuid4().hex[:12]}")
    user_input: str = ""
    conversation_id: str = ""
    priority: TaskPriority = TaskPriority.NORMAL
    status: TaskStatus = TaskStatus.CREATED
    mode: TaskMode = TaskMode.BACKGROUND
    task: Task | None = None
    start_time: float = 0.0
    reason: str = ""          # 终态原因（FAILED/CANCELLED 描述）
    events: list = field(default_factory=list)  # 缓存 TaskEvent
    final_response: str = ""  # 终态候选最终回复（GPT 刀2-C2：Renderer 后 commit 用）
    is_system: bool = False   # True=系统任务(提醒等)，不入对话历史（GPT 硬防线）


class TaskScheduler:
    """
    多 Task 调度器。

    用法：
        scheduler = TaskScheduler()
        scheduler.submit("查天气", "abc")

        while True:
            event = scheduler.poll()  # 非阻塞
            if event:
                # 处理 event（渲染、输出到 SentenceQueue 等）
                pass
            time.sleep(0.05)
    """

    def __init__(self, provider=None, memory=None):
        """
        多 Task 调度器。

        Args:
            provider: 可选的 LLM provider（Dependency Injection，RFC-004 ARCH-001）。
                不传时使用默认 DeepSeekProvider（所有权不变，仍由 Scheduler 持有）；
                传入时 Scheduler 使用调用方提供的实例（Scheduler depends on provider
                behavior, not provider type）。
            memory: 可选的 MemoryManager（GPT 刀2-C2）。创建 Task 时用它取
                conversation_id 的对话历史，传给 Task.history → Planner.plan。
                Scheduler 只传 conversation_id 与 memory 引用，不做历史所有权。
        """
        self._pending: list[SchedulerTask] = []
        self._active_voice: SchedulerTask | None = None
        self._active_bg: list[SchedulerTask] = []
        self._waiting: list[SchedulerTask] = []   # WAITING_CONFIRMATION（M16）
        self._done: list[SchedulerTask] = []

        # 共享组件（延迟初始化）
        self._planner: Planner | None = None
        self._executor: Executor | None = None
        self._renderer = ResponseRenderer()
        self._provider = provider
        self._memory = memory  # MemoryManager 或 None（未接历史时保持原行为）
        self._committed_memory: set[str] = set()  # 已追加历史的 task_id（幂等）
        # M16/E：确认队列（ConfirmationManager）——Task 与 scheduler 确认机制对接
        self._confirm = ConfirmationManager()

        # Voice 独占租赁（M16：显式 lease acquire/release 生命周期）
        self._voice_lease = VoiceLease()

    # ── M16 状态机辅助 ──

    def _make_test_task(self) -> SchedulerTask:
        """构造一个未入队的 SchedulerTask（测试辅助）。"""
        return SchedulerTask(user_input="test", conversation_id="t")

    def _transition(self, st: SchedulerTask, new_status: TaskStatus, reason: str = "") -> bool:
        """校验并执行合法状态转换（RFC-017）。非法转换拒绝并记录，返回 False。"""
        allowed = _VALID_TRANSITIONS.get(st.status, set())
        if new_status not in allowed:
            logger.warning(f"[M16] ILLEGAL transition {st.status.name}->{new_status.name} "
                           f"task={st.id[:8]}")
            return False
        old = st.status
        st.status = new_status
        if reason:
            st.reason = reason
        # 维护 _waiting 注册表
        if new_status == TaskStatus.WAITING_CONFIRMATION:
            if st not in self._waiting:
                self._waiting.append(st)
        elif old == TaskStatus.WAITING_CONFIRMATION:
            if st in self._waiting:
                self._waiting.remove(st)
        # 终态：释放其持有的 voice lease
        if new_status.is_terminal:
            self._voice_lease.release_if_held(st.id)
            if st in self._waiting:
                self._waiting.remove(st)
            if st.mode == TaskMode.VOICE and self._active_voice is st:
                self._active_voice = None
        logger.info(f"[M16] {old.name}->{new_status.name} task={st.id[:8]}")
        return True

    @property
    def voice_owner_count(self) -> int:
        """M16 硬指标：当前 voice 占用数（必须 <=1）。"""
        return 1 if self._voice_lease.is_held else 0

    def _ensure_shared(self):
        if self._planner is None:
            # RFC-004/ARCH-003：改的是 provider creation site，不是 scheduler lifecycle。
            # 未注入（provider=None）→ 默认 DeepSeek；注入 → 直接用调用方实例。
            # ARCH-003：默认创建统一走 factory（Creation 统一，Ownership 不变）。
            # ARCH-008：默认名字经 Selection（Selection 只决策，Factory 创建+验证）。
            if self._provider is None:
                self._provider = create_provider(select_llm_provider())
            self._provider.reset(SYSTEM_PROMPT)
            self._planner = Planner(llm_provider=self._provider)
            self._executor = Executor()

    # ── 公共接口 ──

    def submit(self, user_input: str, conversation_id: str = "",
               priority: TaskPriority = TaskPriority.NORMAL) -> str:
        """
        提交一个新任务。

        Args:
            user_input: 用户输入文本
            conversation_id: 会话 ID
            priority: 优先级

        Returns:
            SchedulerTask.id
        """
        self._ensure_shared()

        # [BLOG:1] submit 入口观测（RFC-003 前置，零逻辑改动）
        logger.info(f"[BLOG:1] submit ENTER user_input={user_input!r} conv={conversation_id!r}")

        st = SchedulerTask(
            user_input=user_input,
            conversation_id=conversation_id,
            priority=priority,
        )
        # CREATED -> QUEUED（入队即注册，保稳定 task_id）
        self._transition(st, TaskStatus.QUEUED)

        logger.info(f"scheduler submit: user_input={user_input!r} priority={priority.name} "
                    f"active_voice={self._active_voice.user_input[:40] if self._active_voice else 'none'} "
                    f"queued={len(self._pending)} "
                    f"bg={len(self._active_bg)}")

        if priority == TaskPriority.HIGH and self._active_voice is not None and self._voice_lease.is_held:
            # HIGH 优先级打断当前 Voice Task → 降级到后台（释放 lease，转 VOICE 给新任务）
            old = self._active_voice
            # RUNNING -> RUNNING 不是合法状态转换；旧代码只是制造 ILLEGAL 日志，
            # 也没有真正写入 reason。抢占只改变 voice ownership / mode 即可。
            old.reason = "preempted-by-high"
            old.mode = TaskMode.BACKGROUND
            self._voice_lease.release(old.id)
            if old not in self._active_bg:
                self._active_bg.append(old)
            self._active_voice = None

        # 尝试进入 Voice：仅当 lease 空闲
        if self._voice_lease.acquire(st.id):
            self._promote_to_voice(st)
        else:
            # 无 voice 权 → 留 QUEUED 等待
            self._pending.append(st)

        return st.id

    def poll(self) -> list[TaskEvent]:
        """
        非阻塞轮询。返回所有就绪的 TaskEvent。

        Returns:
            TaskEvent 列表（可能为空列表）
        """
        events = []

        # 1. 驱动 Active Voice Task
        if self._active_voice is not None:
            av = self._active_voice   # 稳定引用（step 内部可能置 None）
            voice_events = self._step_task(av)
            events.extend(voice_events)

            if av.status.is_terminal:
                if av not in self._done:
                    self._done.append(av)
                if self._active_voice is av:
                    self._active_voice = None
                self._voice_lease.release_if_held(av.id)
                self._promote_next()
            elif av.status == TaskStatus.WAITING_CONFIRMATION:
                # 挂起：让出 voice 槽位（lease 已释放），下一个可进 voice
                if self._active_voice is av:
                    self._active_voice = None
                self._promote_next()

        # 2. 驱动所有 Background Task（一次 step 轮流）
        for bt in list(self._active_bg):
            bg_events = self._step_task(bt)
            events.extend(bg_events)
            if bt.status.is_terminal:
                self._active_bg.remove(bt)
                if bt not in self._done:
                    self._done.append(bt)
                self._voice_lease.release_if_held(bt.id)

        return events

    def has_voice_task(self) -> bool:
        """当前是否有 Task 拥有 Voice 输出权"""
        return self._active_voice is not None

    def waiting_task_ids(self) -> list[str]:
        """当前处于 WAITING_CONFIRMATION 的任务 id 列表（Milestone G 确认/取消路由用）。

        只读查询，供 AgentFacade 判断用户"确认/取消"该 resolve 谁。
        """
        return [st.id for st in self._waiting]

    def status_summary(self) -> str:
        """调试用：打印调度器状态"""
        lines = []
        lines.append(f"Voice: {self._active_voice.user_input[:40] if self._active_voice else 'none'}")
        lines.append(f"Queued: {len(self._pending)}")
        lines.append(f"BG: {len(self._active_bg)}")
        lines.append(f"Terminal: {len(self._done)}")
        lines.append(f"VoiceLease: {self._voice_lease.owner or 'free'}")
        return "\n".join(lines)

    # ── M16 确认 / 取消（RFC-017 Commit2/3）──

    def resolve_confirmation(self, task_id: str, allowed: bool):
        """处理 WAITING_CONFIRMATION：允许→恢复 RUNNING；拒绝→CANCELLED。

        Args:
            task_id: SchedulerTask.id
            allowed: True=用户允许继续；False=拒绝
        """
        st = self._find_task(task_id)
        if st is None or st.status != TaskStatus.WAITING_CONFIRMATION:
            logger.warning(f"[M16] resolve_confirmation on non-waiting task {task_id[:8]}")
            return
        confirm_key = st.task.task_id if st.task is not None else task_id
        if allowed:
            # 注入确认文本到确认队列（Task 下一次 step 的 WAITING_USER 会 consume 并执行）
            self._confirm.route_to(confirm_key, "同意")
            self._transition(st, TaskStatus.RUNNING, reason="user-allowed")
            # 若是 voice 且 lease 空闲 → 恢复 voice；否则后排队
            if st.mode == TaskMode.VOICE and self._voice_lease.acquire(st.id):
                if self._active_voice is None:
                    self._active_voice = st
            elif st.mode == TaskMode.VOICE:
                self._pending.append(st)
        else:
            self._confirm.route_to(confirm_key, "取消")
            self._transition(st, TaskStatus.CANCELLED, reason="user-denied")
            self._voice_lease.release_if_held(st.id)
            self._confirm.unregister(confirm_key)
            self._done.append(st) if st not in self._done else None
            self._promote_next()

    def cancel(self, task_id: str):
        """取消任务（QUEUED / RUNNING / WAITING_CONFIRMATION 均可取消）。

        结果：唯一终态 CANCELLED + Voice Lease 释放 + 队列继续。
        """
        st = self._find_task(task_id)
        if st is None or st.status.is_terminal:
            logger.warning(f"[M16] cancel on missing/terminal task {task_id[:8]}")
            return
        allowed = _VALID_TRANSITIONS.get(st.status, set())
        if TaskStatus.CANCELLED not in allowed:
            logger.warning(f"[M16] cancel illegal from {st.status.name} task={task_id[:8]}")
            return
        self._transition(st, TaskStatus.CANCELLED, reason="cancelled")
        self._voice_lease.release_if_held(st.id)
        # 从队列/active 移除
        if st in self._pending: self._pending.remove(st)
        if st in self._active_bg: self._active_bg.remove(st)
        if self._active_voice is st: self._active_voice = None
        if st not in self._done: self._done.append(st)
        if self._active_voice is None:
            self._promote_next()

    def _find_task(self, task_id: str) -> SchedulerTask | None:
        """按 task_id 查找任务（pending / active_voice / active_bg / waiting / done）。

        兼容两种 id：SchedulerTask.id（st-xxx）与 Task 内部 id（task-xxx，事件携带的）。
        """
        for st in self._pending:
            if st.id == task_id or (st.task and st.task.task_id == task_id): return st
        if self._active_voice is not None and (
            self._active_voice.id == task_id
            or (self._active_voice.task and self._active_voice.task.task_id == task_id)
        ):
            return self._active_voice
        for st in self._active_bg:
            if st.id == task_id or (st.task and st.task.task_id == task_id): return st
        for st in self._waiting:
            if st.id == task_id or (st.task and st.task.task_id == task_id): return st
        for st in self._done:
            if st.id == task_id or (st.task and st.task.task_id == task_id): return st
        return None

    def terminal_counts(self) -> dict:
        """M16 硬指标：终态统计（TaskSucceeded/Failed/Cancelled 累加）。"""
        c = {TaskStatus.SUCCEEDED: 0, TaskStatus.FAILED: 0, TaskStatus.CANCELLED: 0}
        for st in self._done:
            if st.status in c:
                c[st.status] += 1
        return c

    # ── 内部方法 ──

    def _step_task(self, st: SchedulerTask) -> list[TaskEvent]:
        """驱动一个 Task 的 step()，返回产出的事件。

        M16 异常恢复：Task 创建 / step 抛异常 → FAILED（终态）+ Voice Lease 释放，
        队列继续推进（不 crash poll）。
        WAITING_CONFIRMATION 的任务跳过（等待 resolve_confirmation，不继续 step）。
        """
        if st.status == TaskStatus.WAITING_CONFIRMATION:
            # 挂起等待用户确认，不推进（M16：等待时不执行动作、不持 Voice Lease）
            return []
        try:
            return self._step_task_unsafe(st)
        except Exception as e:
            logger.error(f"[M16] step exception task={st.id[:8]}: {e!r}")
            if not st.status.is_terminal:
                self._transition(st, TaskStatus.FAILED, reason=f"step-exc: {e!r}")
                self._voice_lease.release_if_held(st.id)
                if self._active_voice is st:
                    self._active_voice = None
                if st not in self._done:
                    self._done.append(st)

            # 不能静默失败：Production Voice Runtime 此时通常已经在 PROCESSING。
            # 若返回 []，不会产生 Sentence/TTS_STARTED/TTS_FAILED，Controller 只能
            # 等 watchdog 强制恢复。用现有 TOOL_FAILED 事件作为统一可见失败语义。
            event_task_id = (
                st.task.task_id
                if st.task is not None and getattr(st.task, "task_id", "")
                else st.id
            )
            event = TaskEvent(
                TaskEventType.TOOL_FAILED,
                event_task_id,
                text="处理请求时发生错误，请再试一次。",
                data={"error_type": type(e).__name__},
            )
            st.events.append(event)
            self._record_final_response(st, event, failed=True)
            return [event]

    def _step_task_unsafe(self, st: SchedulerTask) -> list[TaskEvent]:
        """实际 step 逻辑（无异常防护，供 _step_task 包裹）。"""
        if st.task is None:
            # 首次 step → 创建 Task
            tools_desc = self._build_tools_desc()
            # [BLOG:2] Task 创建观测（RFC-003 前置）
            logger.info(f"[BLOG:2] task CREATE for {st.user_input!r} task_id={st.id[:12]} tools_desc_len={len(tools_desc)}")
            # GPT 刀2-C2：若接了 MemoryManager，创建 Task 时取该会话的**纯历史**
            # （system+旧轮次，不含当前 user）传给 Task.history → Planner.plan。
            # 当前 user/tools_desc 由 Planner 的 prompt 携带（避免 tools_desc 丢失）。
            # 未接 memory → Task.history=[]（保持原无上下文行为）。
            history = []
            if self._memory is not None:
                try:
                    history = self._memory.get_history(st.conversation_id)
                    logger.info(f"[MEM] history_rounds={len(history)} conv={st.conversation_id!r}")
                except Exception as e:
                    logger.warning(f"[MEM] get_history failed: {e!r}; using empty history")
            st.task = Task(
                user_input=st.user_input,
                planner=self._planner,
                executor=self._executor,
                tools_desc=tools_desc,
                conversation_id=st.conversation_id,
                confirm_queue=self._confirm,   # M16/E：确认机制对接
                history=history,
            )
            self._confirm.register(st.task.task_id)   # 用 Task 的 task_id（consume 用这个）

        # [BLOG:3] step 前观测（每次 step 打一次，低频）
        logger.info(f"[BLOG:3] step ENTER task_id={st.id[:12]} status={st.status} phase={getattr(st.task, 'phase', '?')}")
        event = st.task.step()
        st.events.append(event)
        logger.info(f"[BLOG:4] step EXIT task_id={st.id[:12]} event={event.type} "
                    f"text_len={len(event.text or '')} text={event.text[:40]!r}")

        # ── M16 事件 → 状态转换（RFC-017）──

        # 完成
        if event.type == TaskEventType.FINISH:
            self._transition(st, TaskStatus.SUCCEEDED, reason="finish")
            self._voice_lease.release_if_held(st.id)
            self._record_final_response(st, event)  # 记候选最终回复，poll 渲染后 commit
            return [event]

        # 只有 ASK_CONFIRM 表示真的需要外部确认。
        # WAITING 也被 Task 用作“内部继续下一步”的非阻塞调度事件；旧代码把二者
        # 混为一谈，会让所有多步 AUTO 计划在第一步后错误进入 WAITING_CONFIRMATION。
        if event.type == TaskEventType.ASK_CONFIRM:
            if st.status == TaskStatus.RUNNING:
                self._transition(st, TaskStatus.WAITING_CONFIRMATION, reason="await-user")
                self._voice_lease.release(st.id)
            return [event]

        if event.type == TaskEventType.WAITING:
            return [event]

        # Tool 失败 / Blocked → FAILED（终态）
        if event.type in (TaskEventType.TOOL_FAILED, TaskEventType.TOOL_BLOCKED):
            self._transition(st, TaskStatus.FAILED,
                             reason=f"{event.type.value} text={event.text[:40]!r}")
            self._voice_lease.release_if_held(st.id)
            self._record_final_response(st, event, failed=True)
            return [event]

        # 只有 Voice Task 产出的事件才需要返回
        if st.mode == TaskMode.VOICE and st.status == TaskStatus.RUNNING:
            return [event]

        # Background Task 产出的事件缓存但不处理——直到升为 Voice
        return []

    def _record_final_response(self, st, event, failed: bool = False):
        """任务进入终态时，缓存候选最终回复（不立即 commit）。

        GPT 刀2-C2 复审 C：Memory 提交应在 Renderer 之后（用户实际听到的文本），
        非事件原文。这里只记录候选；真正 append_turn 由 BrainDispatcher.poll()
        渲染出可见句子后调用 commit_delivered 执行。
        """
        reply = (event.text or "").strip()
        if failed and not reply:
            reply = f"执行失败：{getattr(event, 'type', '')}"
        st.final_response = reply

    def commit_delivered(self, st, rendered_text: str):
        """Renderer 之后、Sentence 入队成功时提交 Memory（GPT 刀2-C2 复审 C）。

        只在：task 是用户任务（非 SYSTEM）、终态、有最终可见回复、且未提交过时
        append_turn(conv_id, user_input, rendered_text)。task_id 级幂等。
        """
        if self._memory is None:
            return
        if st.id in self._committed_memory:
            return
        # 硬防线（GPT 刀2-C2 收尾）：系统任务(reminder等)不写入对话历史。
        # 当前 reminder 走独立 SchedulerDeliverySink 不经过此处，但未来重构若
        # 接入同一 Dispatcher，由任务语义决定而非路由偶然。
        if getattr(st, 'is_system', False):
            self._committed_memory.add(st.id)
            return
        rendered = (rendered_text or "").strip()
        if not rendered:
            return
        # 用户任务排除：确认/取消 & System 提醒不提交（通过 conversation/user_input 判定
        # 已在调用侧过滤；此处兜底：空 conversation 且 user_input 形同系统文本则不提交）
        user_input = (st.user_input or "").strip()
        if not user_input:
            self._committed_memory.add(st.id)
            return
        try:
            self._memory.append_turn(st.conversation_id, user_input, rendered)
            self._committed_memory.add(st.id)
            logger.info(f"[MEM] committed conv={st.conversation_id!r} "
                        f"user={user_input[:20]!r} reply={rendered[:20]!r}")
        except Exception as e:
            logger.warning(f"[MEM] append_turn failed: {e!r}")

    def _promote_to_voice(self, st: SchedulerTask):
        """M16：将任务提升为 Voice 运行（mode=VOICE + hold lease + active_voice）。"""
        self._voice_lease.acquire(st.id)
        st.mode = TaskMode.VOICE
        self._transition(st, TaskStatus.RUNNING) if st.status == TaskStatus.QUEUED else None
        st.start_time = time.time()
        self._active_voice = st

    def _promote_next(self):
        """从 Pending 队列或 Background 中提升一个 Task 进入 Voice（RFC-017 FIFO）。"""
        # 先尝试 QUEUED 任务（FIFO）
        if self._pending:
            next_st = self._pending.pop(0)
            self._promote_to_voice(next_st)
        elif self._active_bg:
            bg = self._active_bg.pop(0)
            self._promote_to_voice(bg)

    def _build_tools_desc(self) -> str:
        """从 Registry 构建工具描述"""
        try:
            from tools.registry import get_registry
            reg = get_registry()
            tools = reg.list_tools()
            parts = []
            for t in tools:
                fn = t.get("function", {}) if isinstance(t, dict) else {}
                name = fn.get("name", "?")
                desc = fn.get("description", "")
                # 从 description 提取参数提示（reminder 等 tool 的 execute 参数名）
                parts.append(f"- {name}: {desc}")
            return "\n".join(parts) if parts else "暂无可用工具"
        except Exception:
            return "暂无可用工具"


# ── 兼容层：让现有 Brain Worker 可以透明切换到 Scheduler ──

class BrainDispatcher:
    """
    兼容 Brain Worker 的 Dispatcher 模式。

    替换：Brain Worker 内部对 Task 的直接管理，
    用 Scheduler 替代。

    对外接口与旧 BrainWorker._step() 一致。
    """

    def __init__(self, provider=None, memory=None):
        self.scheduler = TaskScheduler(provider=provider, memory=memory)
        self._renderer = ResponseRenderer()
        # 已渲染最终播报的 task_id 集合 —— FINISH 幂等，防止同一任务双播。
        # GPT 刀2-C1 补充检查：Renderer 只能保证“每个 FINISH 渲染一次”，
        # 不能保证上游不会发两个 FINISH，需在输出层做幂等。
        self._rendered_final_task_ids: set[str] = set()
        # 已播报 TOOL_FAILED 的 task_id —— 失败路径避免双播（TOOL_FAILED 播完，
        # 紧随的失败 FINISH 不再播）。
        self._rendered_fail_task_ids: set[str] = set()

    def submit(self, user_input: str, conversation_id: str = ""):
        """提交用户输入"""
        return self.scheduler.submit(user_input, conversation_id)

    def poll(self) -> list:
        """轮询 TaskEvent 并渲染为 Sentence 列表（含最终播报幂等）"""
        events = self.scheduler.poll()
        # [BLOG:5] poll 事件观测（RFC-003 前置）
        if events:
            logger.info(f"[BLOG:5] poll got {len(events)} events: "
                        f"{[e.type.name for e in events]}")
        all_sentences = []
        for event in events:
            task_id = getattr(event, 'task_id', '') or ''
            etype = getattr(event, 'type', None)

            # ── 幂等：同一 task_id 的 FINISH 只播第一次 ──
            if etype is not None and etype.name == 'FINISH':
                if task_id in self._rendered_final_task_ids:
                    continue  # 已播过，跳过（防上游重复发 FINISH）
                self._rendered_final_task_ids.add(task_id)

            # ── 失败路径避免双播：TOOL_FAILED 已播 → 紧随的失败 FINISH 不再播 ──
            if etype is not None and etype.name == 'TOOL_FAILED':
                self._rendered_fail_task_ids.add(task_id)
            elif etype is not None and etype.name == 'FINISH':
                if task_id in self._rendered_fail_task_ids:
                    continue  # 失败总结已由 TOOL_FAILED 播过

            sentences = self._renderer.render_to_sentences(
                event, conversation_id=task_id
            )
            if sentences:
                logger.info(f"[BLOG:6] render {len(sentences)} sentences from "
                            f"{getattr(event, 'type', '?')}")
            all_sentences.extend(sentences)

            # ── Memory commit（GPT 刀2-C2 复审 C）：Renderer 之后、句子入队时提交 ──
            # 仅终态事件（FINISH / TOOL_FAILED / TOOL_BLOCKED / FAILED 类）且有可见
            # 回复时，用 Renderer 确认后的完整文本 commit（非事件原文）。
            # 提交内容 = 拼接本次渲染的全部句子文本（用户实际听到的）。
            if sentences and etype is not None and etype.name in (
                'FINISH', 'TOOL_FAILED', 'TOOL_BLOCKED', 'FAILED'
            ):
                st = self.scheduler._find_task(task_id)
                if st is not None:
                    rendered_text = "".join(s.text for s in sentences)
                    self.scheduler.commit_delivered(st, rendered_text or st.final_response)
        return all_sentences

    def has_voice(self) -> bool:
        return self.scheduler.has_voice_task()
