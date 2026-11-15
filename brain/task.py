"""
brain/task.py — § Task 状态机（事件驱动版）

状态转移（step() 驱动，永不阻塞）：

  INIT → PLANNING → EXECUTING ─→ OBSERVING ─→ RESPONDING ─→ DONE
                       │            │
                       ├─ WAITING   ├─ RETRY → EXECUTING
                       │            ├─ FAIL  → 下一步 / DONE
                       │            └─ FINISH → RESPONDING
                       │
                  ┌────┴────┐
                  │  BLOCK  │（安全拦截 → FAILED → 跳过）
                  └─────────┘

WAITING 状态：Task 等待外部输入（用户确认、验证码等），
             step() 立即返回 WAITING 事件，不阻塞线程。

TaskEvent Stream：所有状态变更都输出 TaskEvent，
                 Brain Worker 作为 Dispatcher 只做 match(event.type)
"""
from enum import Enum, auto
from brain.planner import Step, StepStatus, Planner, NextAction
from uuid import uuid4


class TaskState(Enum):
    INIT = auto()
    PLANNING = auto()
    EXECUTING = auto()
    OBSERVING = auto()
    WAITING_USER = auto()     # 等待用户确认/输入（非阻塞）
    RESPONDING = auto()
    DONE = auto()


class TaskEventType(Enum):
    """Task 输出的事件类型 —— Brain Worker 的唯一输入"""
    RESPOND = "respond"               # 需要 TTS 输出回复
    TOOL_STARTED = "tool_started"     # Tool 开始执行
    TOOL_FINISHED = "tool_finished"   # Tool 执行完成
    TOOL_FAILED = "tool_failed"       # Tool 执行失败
    TOOL_BLOCKED = "tool_blocked"     # Tool 被安全策略拦截
    ASK_CONFIRM = "ask_confirm"       # 需要用户确认
    WAITING = "waiting"               # Task 在等待外部输入（非阻塞 idle 循环）
    RETRY = "retry"                   # 正在重试
    FINISH = "finish"                 # Task 完成


class TaskEvent:
    """Task 输出的事件 —— Brain Worker 只 match 这个"""
    def __init__(self, type_: TaskEventType, task_id: str, text: str = "",
                 step_index: int = -1, data: dict | None = None):
        self.type = type_
        self.task_id = task_id
        self.text = text          # 最重要的字段 —— 多数事件只需要 text
        self.step_index = step_index
        self.data = data or {}

    def __repr__(self):
        return f"<TaskEvent {self.type.value} task={self.task_id[:8]} text={self.text[:30]!r}>"


class Task:
    """
    一次用户请求的任务状态机，事件驱动。

    使用方式（Brain Worker Dispatcher 模式）：
      task = Task(user_input, planner, executor, confirm_queue)
      while not task.done:
          event = task.step()
          match event.type:
              case TaskEventType.RESPOND:
                  renderer.render(event.text)
              case TaskEventType.ASK_CONFIRM:
                  SentenceQueue.put(event.text)  # TTS 播报
              case _:
                  pass

    关键设计：
      - step() 永不阻塞：WAITING 状态返回 WAITING 事件，不等待外部输入
      - 每个 Task 有唯一 task_id，日志可追溯
      - 所有输出统一为 TaskEvent，不直接操作 Queue
    """

    def __init__(self, user_input: str, planner: Planner, executor,
                 confirm_queue=None,
                 tools_desc: str = "", conversation_id: str = "",
                 history: list[dict] | None = None):
        self.task_id = f"task-{uuid4().hex[:12]}"
        self.user_input = user_input
        self.planner = planner
        self.executor = executor
        self.confirm_queue = confirm_queue  # ConfirmationManager 提供的队列
        self.tools_desc = tools_desc
        self.conversation_id = conversation_id
        self.history = history or []

        self.state: TaskState = TaskState.INIT
        self.steps: list[Step] = []
        self.current_step_index: int = 0
        self.final_reply: str = ""
        self.total_api_calls: int = 0

        # 重试相关
        self._max_retries = 2
        self._pending_retry = False

        # 保存部分执行结果用于 resume
        self._pending_step_result = None

        # 已获用户授权的步骤。确认后的瞬时失败允许重试，但不能再次索要
        # 同一份授权；步骤参数在重试期间保持不变。
        self._confirmed_step_indexes: set[int] = set()

        # 安全栅栏：防止死循环
        self._safe_max_steps = 60  # 最多 60 次 step() 后强制 DONE
        self._safe_step_count = 0

    @property
    def done(self) -> bool:
        return self.state in (TaskState.DONE,)

    @property
    def current_step(self) -> Step | None:
        if 0 <= self.current_step_index < len(self.steps):
            return self.steps[self.current_step_index]
        return None

    def step(self) -> TaskEvent:
        """
        驱动一次状态转移。永不阻塞。

        Task 是有限状态机，每次 step() 完成一次原子转移。
        如果遇到需要等待外部输入的环节（如 WAITING_USER），
        返回 WAITING 事件，让 Brain Worker 下次再 step()。
        """
        # ── 安全栅栏：防止死循环 ──
        self._safe_step_count += 1
        if self._safe_step_count > self._safe_max_steps:
            self.state = TaskState.DONE
            return TaskEvent(TaskEventType.FINISH, self.task_id,
                             text="[安全栅栏] 步骤数超限，自动终止")

        match self.state:

            # ──────────── INIT → PLANNING ────────────
            case TaskState.INIT:
                self.state = TaskState.PLANNING
                self.steps = self.planner.plan(
                    self.user_input, self.history, self.tools_desc
                )
                # Tool 的幂等来源必须来自 Runtime task identity，而不是让 LLM 自己
                # 猜/提供。Notes/Memory 会由 Executor 使用此字段注入 source_task_id，
                # 这样执行成功后即使 observe/retry 异常也不会重复落盘。
                for planned_step in self.steps:
                    planned_step.source_task_id = self.task_id
                self.total_api_calls += 1

                if not self.steps:
                    # 纯对话，不需要 Tool → 走 finish_message 生成 LLM 回复
                    self.state = TaskState.DONE
                    reply = self.planner.finish_message(self.steps, self.history)
                    return TaskEvent(TaskEventType.FINISH, self.task_id,
                                     text=reply, step_index=-1)

                # 有步骤 → 立即进入 EXECUTING
                self.current_step_index = 0
                self.state = TaskState.EXECUTING
                return TaskEvent(TaskEventType.TOOL_STARTED, self.task_id,
                                 text=f"已规划{len(self.steps)}个步骤",
                                 step_index=0)

            # ──────────── PLANNING ────────────
            case TaskState.PLANNING:
                # 中间状态，实际执行从 EXECUTING 开始
                # 正常流程不会"卡"在这里
                return self.step()

            # ──────────── EXECUTING ────────────
            case TaskState.EXECUTING:
                step = self.current_step
                if step is None:
                    # 没有更多步骤 → 结束
                    return self._finish()

                step.status = StepStatus.RUNNING
                if self.current_step_index in self._confirmed_step_indexes:
                    exec_result = self.executor.run_with_confirm(step, confirmed=True)
                else:
                    exec_result = self.executor.run(step)

                # 3 种结果分支
                if exec_result.blocked:
                    step.status = StepStatus.FAILED
                    step.error = exec_result.error
                    self.current_step_index += 1
                    return TaskEvent(TaskEventType.TOOL_BLOCKED, self.task_id,
                                     text=f"操作已被安全策略禁止：{exec_result.error}",
                                     step_index=self.current_step_index - 1,
                                     data={"tool": step.tool, "args": step.args})

                if exec_result.needs_confirm:
                    self.state = TaskState.WAITING_USER
                    desc = self.executor.permission.describe(step.tool, step.args)
                    confirm_text = f"需要你的确认才能执行：{desc}。同意吗？"
                    # 保存信息用于恢复
                    self._pending_step_result = exec_result
                    return TaskEvent(TaskEventType.ASK_CONFIRM, self.task_id,
                                     text=confirm_text,
                                     step_index=self.current_step_index,
                                     data={"tool": step.tool, "args": step.args,
                                           "confirm_desc": desc})

                # 正常执行结果 → 观察
                self.state = TaskState.OBSERVING
                # ⚠️ AAAUTO fix：AUTO 路径必须保存执行结果供 observe 观察。
                # 否则 OBSERVING 分支 result=step.result or _pending_step_result 会取到 None，
                # observe(None) 误判 is_error=True → 明明成功却 RETRY→FAIL('Unknown error')。
                # notes/reminder 走 CONFIRM 路径（存 _pending_step_result）未暴露；
                # calculator 是第一个 AUTO 真实工具，真实验收 Golden Path 暴露此断点。
                step.result = exec_result
                return TaskEvent(TaskEventType.TOOL_FINISHED, self.task_id,
                                 text=exec_result.data,
                                 step_index=self.current_step_index,
                                 data={"tool": step.tool, "args": step.args,
                                       "success": exec_result.success})

            # ──────────── OBSERVING ────────────
            case TaskState.OBSERVING:
                step = self.current_step
                if step is None:
                    return self._finish()

                # 构造观察输入
                result = step.result if step.result else self._pending_step_result
                self._pending_step_result = None

                action, insert_step = self.planner.observe(step, result)

                match action:
                    case NextAction.RETRY:
                        # retry_count 的唯一所有者是 Planner.observe()。旧代码在这里
                        # 又 +1，导致 max_retries=2 时第一次失败就从 1 变 2 并直接
                        # 判耗尽，实际上一次重试都没有发生。Task 只负责状态转移。
                        self.state = TaskState.EXECUTING
                        return TaskEvent(TaskEventType.RETRY, self.task_id,
                                         text=f"正在重试第{step.retry_count}次",
                                         step_index=self.current_step_index,
                                         data={"tool": step.tool,
                                               "retry_count": step.retry_count})

                    case NextAction.FAIL:
                        self._confirmed_step_indexes.discard(self.current_step_index)
                        step.status = StepStatus.FAILED
                        self.current_step_index += 1
                        return TaskEvent(TaskEventType.TOOL_FAILED, self.task_id,
                                         text=step.error,
                                         step_index=self.current_step_index - 1,
                                         data={"tool": step.tool, "error": step.error})

                    case NextAction.CONTINUE:
                        self._confirmed_step_indexes.discard(self.current_step_index)
                        step.status = StepStatus.SUCCESS
                        self.current_step_index += 1
                        if self.current_step_index >= len(self.steps):
                            return self._finish()
                        self.state = TaskState.EXECUTING
                        # 返回 CONTINUE 事件，Brain Worker 下次 step() 触发 EXECUTING
                        return TaskEvent(TaskEventType.WAITING, self.task_id,
                                         text=f"继续执行步骤 {self.current_step_index}",
                                         step_index=self.current_step_index)

                    case NextAction.INSERT:
                        if insert_step:
                            self.steps.insert(self.current_step_index + 1, insert_step)
                        self.current_step_index += 1
                        if self.current_step_index >= len(self.steps):
                            return self._finish()
                        self.state = TaskState.EXECUTING
                        return TaskEvent(TaskEventType.WAITING, self.task_id,
                                         text=f"插入并继续步骤 {self.current_step_index}",
                                         step_index=self.current_step_index)

                    case NextAction.FINISH:
                        self._confirmed_step_indexes.discard(self.current_step_index)
                        step.status = StepStatus.SUCCESS
                        return self._finish()

                    case _:
                        return TaskEvent(TaskEventType.TOOL_FAILED, self.task_id,
                                         text=f"未知观察结果: {action}")

            # ──────────── WAITING_USER（非阻塞轮询） ────────────
            case TaskState.WAITING_USER:
                if self.confirm_queue is None:
                    # 没有 confirm_queue → 默认跳过（安全策略）
                    self._skip_current_step()
                    return TaskEvent(TaskEventType.WAITING, self.task_id,
                                     text="跳过需要确认的步骤")

                # 使用 ConfirmationManager.consume() — 不阻塞
                confirm_text = self.confirm_queue.consume(self.task_id)
                if confirm_text is None:
                    return TaskEvent(TaskEventType.WAITING, self.task_id,
                                     text="等待用户确认中...",
                                     step_index=self.current_step_index)

                # 判断用户回复
                is_confirmed = self._parse_confirmation(confirm_text)

                if not is_confirmed:
                    self._skip_current_step()
                    return TaskEvent(TaskEventType.RESPOND, self.task_id,
                                     text="已取消",
                                     step_index=self.current_step_index)

                # 用户确认 → 执行
                step = self.current_step
                if step is None:
                    return self._finish()

                # 使用确认后执行通道
                self._confirmed_step_indexes.add(self.current_step_index)
                exec_result = self.executor.run_with_confirm(step, confirmed=True)
                self.state = TaskState.OBSERVING
                self._pending_step_result = exec_result
                return TaskEvent(TaskEventType.TOOL_STARTED, self.task_id,
                                 text=f"正在执行确认的操作",
                                 step_index=self.current_step_index,
                                 data={"tool": step.tool})

            # ──────────── RESPONDING ────────────
            case TaskState.RESPONDING:
                # 已在此状态，外部应该已经消费了 RESPOND 事件
                # 如果是 step() 再次进入，说明需要重新生成回复文本
                return self._finish()

            # ──────────── DONE ────────────
            case TaskState.DONE:
                return TaskEvent(TaskEventType.FINISH, self.task_id, text=self.final_reply)

        # fallback
        return TaskEvent(TaskEventType.FINISH, self.task_id, text="")

    # ──────────── 外部输入 ────────────

    def feed_confirm(self, confirm_text: str) -> bool:
        """
        外部注入确认文本。仅在 WAITING_USER 状态有效。
        调用后状态离开 WAITING_USER（进入 OBSERVING 或 EXECUTING）。
        Returns: True=确认，False=取消/跳过
        """
        if self.state != TaskState.WAITING_USER:
            return False
        is_confirmed = self._parse_confirmation(confirm_text)
        if is_confirmed:
            # 用户确认 → 执行确认的操作，进入 OBSERVING
            step = self.current_step
            if step is not None:
                self._confirmed_step_indexes.add(self.current_step_index)
                exec_result = self.executor.run_with_confirm(step, confirmed=True)
                self.state = TaskState.OBSERVING
                self._pending_step_result = exec_result
        else:
            self._skip_current_step()
        return is_confirmed

    def resume(self, confirmed: bool = True):
        """兼容旧接口：确认/取消后继续。用 step() 驱动。"""
        if self.state != TaskState.WAITING_USER:
            return
        if not confirmed:
            self._skip_current_step()

    # ──────────── 内部方法 ────────────

    def _finish(self) -> TaskEvent:
        """生成最终回复并结束 Task"""
        self.state = TaskState.RESPONDING
        self.final_reply = self.planner.finish_message(self.steps, self.history)
        # 检查是否有纯对话需要
        if not self.final_reply and not self.steps:
            self.state = TaskState.DONE
            return TaskEvent(TaskEventType.FINISH, self.task_id, text="")

        self.state = TaskState.DONE
        return TaskEvent(TaskEventType.RESPOND, self.task_id,
                         text=self.final_reply or "")

    def _skip_current_step(self):
        """跳过当前步骤（用户取消/超时）"""
        step = self.current_step
        if step:
            step.status = StepStatus.SKIPPED
        self._confirmed_step_indexes.discard(self.current_step_index)
        self.current_step_index += 1
        self.state = TaskState.EXECUTING

    def _parse_confirmation(self, text: str) -> bool:
        """解析用户确认文本"""
        confirm_keywords = ["确认", "同意", "是", "好的", "可以", "对", "嗯", "是的",
                            "确认执行", "确认删除", "确认操作", "确定"]
        cancel_keywords = ["取消", "不用", "不", "算了", "不要", "不了", "不需要",
                           "取消操作", "取消删除"]
        text_lower = text.lower().strip()
        for kw in cancel_keywords:
            if kw in text_lower:
                return False
        for kw in confirm_keywords:
            if kw in text_lower:
                return True
        return False  # 默认不确认（安全）

    def summary(self) -> str:
        """任务摘要（调试用）"""
        lines = []
        lines.append(f"Task[{self.task_id[:8]}]: {self.user_input[:50]}")
        lines.append(f"State: {self.state.name}")
        lines.append(f"Steps: {len(self.steps)}")
        for i, s in enumerate(self.steps):
            current = " ←" if i == self.current_step_index else ""
            lines.append(f"  [{i}] {s.tool}({s.args}) -> {s.status.value}{current}")
        lines.append(f"API calls: {self.total_api_calls}")
        lines.append(f"Final: {self.final_reply[:80]}" if self.final_reply else "Final: (none)")
        return "\n".join(lines)
