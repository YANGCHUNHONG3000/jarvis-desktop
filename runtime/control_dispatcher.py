"""
control_dispatcher.py — Control Dispatcher (RFC-001 Phase 1)

职责：替代 ControlQueue 的多消费者广播，作为 Control Plane 的唯一事件分发层。

Controller 不再直接写 ControlQueue。改为通过 Dispatcher 广播给所有注册的 Listener。

用法：
    dispatcher = ControlDispatcher()
    dispatcher.register(capture)
    dispatcher.register(player)
    dispatcher.register(tts_worker)
    controller.set_dispatcher(dispatcher)

    # Controller 调用
    dispatcher.broadcast(RuntimeEvent.INTERRUPT, {"conversation_id": "..."})

所有注册的 Listener 在其 on_control_event() 中收到事件。
"""
import time
from typing import Any, Protocol

from utils.logger import get_logger

logger = get_logger("control_dispatcher")


class ControlListener(Protocol):
    """控制事件接收者协议。任何 Worker 实现此协议即可注册。"""

    def on_control_event(self, event: Any, payload: dict | None = None) -> None:
        ...


class ControlDispatcher:
    """Control Dispatcher — 一对多广播控制事件。

    不持有 Controller 引用，不持有关闭逻辑。
    仅负责注册 Listener 和广播事件。
    """

    def __init__(self):
        self._listeners: list[ControlListener] = []
        self._dispatch_count = 0
        self._error_count = 0

    # ── 注册 ──

    def register(self, listener: ControlListener):
        """注册一个控制事件接收者"""
        if listener not in self._listeners:
            self._listeners.append(listener)
            logger.debug(f"ControlListener registered: {listener.__class__.__name__}")

    def unregister(self, listener: ControlListener):
        """注销一个控制事件接收者"""
        if listener in self._listeners:
            self._listeners.remove(listener)
            logger.debug(f"ControlListener unregistered: {listener.__class__.__name__}")

    # ── 广播 ──

    def broadcast(self, event: Any, payload: dict | None = None):
        """向所有注册的 Listener 广播事件。

        遍历副本避免 modify-while-iterating。
        每个 Listener 独立 try/except，一个失败不影响其他。
        """
        self._dispatch_count += 1
        delivered = 0
        for listener in list(self._listeners):
            name = listener.__class__.__name__
            try:
                listener.on_control_event(event, payload)
                delivered += 1
            except Exception as e:
                self._error_count += 1
                logger.error(
                    f"ControlListener {name} failed on event {event}: {e}"
                )
        total = len(self._listeners)
        logger.info(
            f"[CTRL] Broadcast {event} → delivered {delivered}/{total}"
        )

    # ── 统计 ──

    def summary(self) -> dict:
        return {
            "listeners": len(self._listeners),
            "dispatch_count": self._dispatch_count,
            "error_count": self._error_count,
        }
