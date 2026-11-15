"""
utils/queue_manager.py — § ConfirmationManager

职责：管理等待用户确认的 Task 队列。

设计原则：
  - Controller 不知道 Task 的内部状态
  - ConfirmationManager 是 Controller 和 Brain Worker 之间的桥梁
  - Task 注册自己 → ConfirmationManager 绑定 task_id → 外部注入确认文本

流程：
  1. Brain Worker 创建 Task 时注册 task_id 到 ConfirmationManager
  2. Task.step() 进入 WAITING_USER 状态 → 输出 ASK_CONFIRM 事件
  3. TTS 播报确认提示
  4. 下一轮 ASR 结果被 Controller 路由到 ConfirmationManager
  5. Brain Worker 下一轮 step() 时检查 consume(task_id) → 注入
  6. Task.feed_confirm() 处理确认/取消

扩展性：
  以后 WAIT_LOGIN / WAIT_CAPTCHA / WAIT_FILE / WAIT_PASSWORD 都可以
  复用同一个管理模型。
"""
import threading
from collections import OrderedDict
from utils.logger import get_logger

logger = get_logger("confirm")


class ConfirmationManager:
    """
    等待确认的管理器。

    Task 注册后，外部（Controller）可以通过 route() 注入确认文本，
    Brain Worker 通过 consume() 获取。

    线程安全。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: dict[str, list[str]] = OrderedDict()

    def has_pending(self) -> bool:
        """是否有任何 Task 在等待确认"""
        with self._lock:
            return len(self._pending) > 0

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def route_to(self, task_id: str, text: str) -> bool:
        """
        指定 task_id 注入确认文本（M16 scheduler resolve_confirmation 用）。

        返回 True=成功注入；False=该 task 不在等待队列。
        """
        with self._lock:
            if task_id not in self._pending:
                return False
            self._pending[task_id].append(text)
            return True

    def register(self, task_id: str):
        """Task 注册（在创建时调用）"""
        with self._lock:
            self._pending.setdefault(task_id, [])
            logger.debug(f"Registered task {task_id[:8]}")

    def unregister(self, task_id: str):
        """Task 取消注册（完成时调用）"""
        with self._lock:
            self._pending.pop(task_id, None)
            logger.debug(f"Unregistered task {task_id[:8]}")

    def route(self, asr_text: str) -> bool:
        """
        外部注入 ASR 文本。路由到最近的一个等待 Task。

        Args:
            asr_text: 用户说的确认/取消文本

        Returns:
            True=路由成功，False=无等待 Task
        """
        with self._lock:
            if not self._pending:
                return False
            # 路由到最近注册的 Task
            task_id = next(iter(self._pending))
            self._pending[task_id].append(asr_text)
            logger.info(f"Routed \"{asr_text}\" to task {task_id[:8]}")
            return True

    def consume(self, task_id: str, timeout: float = 0) -> str | None:
        """
        Brain Worker 轮询确认文本。

        Args:
            task_id: 当前 Task ID
            timeout: 等待时间（秒），0=不阻塞

        Returns:
            确认文本，或 None（无消息）
        """
        with self._lock:
            queue = self._pending.get(task_id)
            if not queue:
                return None
            if queue:
                return queue.pop(0)
            return None
