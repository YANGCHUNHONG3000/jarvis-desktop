"""
brain/renderer.py — § Response Renderer

职责：把 TaskEvent 渲染成 TTS 可消费的 Sentence 列表。

设计原则：
  - Renderer 输出 Response 对象（含 text + emotion + interruptible 等元数据）
  - TTS 负责把 Response → Sentence[]
  - 未来 GUI/Notification/Email 可复用 Response，不绑死 TTS

接口：
  render(event: TaskEvent) → Response
  Response → segment() → Sentence[]
"""
from utils.payloads import Sentence


class Response:
    """
    渲染后的回复对象。

    属性：
      text: 纯文本
      emotion: TTS 情感（默认 "neutral"）
      interruptible: 是否允许被语音打断（默认 True）
      priority: 优先级（0=普通，1=紧急，2=系统消息）
      extra: 扩展字段（供未来 Dashboard/Notification 使用）
    """
    def __init__(self, text: str = "", emotion: str = "neutral",
                 interruptible: bool = True, priority: int = 0,
                 extra: dict | None = None):
        self.text = text
        self.emotion = emotion
        self.interruptible = interruptible
        self.priority = priority
        self.extra = extra or {}

    def __repr__(self):
        return f"<Response text={self.text[:40]!r} emotion={self.emotion}>"

    def __bool__(self):
        return bool(self.text.strip())

    def is_empty(self) -> bool:
        return not self.text.strip()

    @property
    def sentences(self) -> list[str]:
        """按标点拆句，标点保留在句尾"""
        import re
        parts = re.split(r"([。？！.!?…\n]+)", self.text)
        result = []
        for i in range(0, len(parts), 2):
            s = parts[i].strip()
            punct = parts[i + 1] if i + 1 < len(parts) else ""
            if s:
                result.append(s + punct)
            elif punct:
                result.append(punct)
        return [s.strip() for s in result if s.strip()]


class ResponseRenderer:
    """
    渲染器 — 把 TaskEvent 渲染为 Response。

    职责：
      1. 根据 TaskEventType 选择渲染策略
      2. 输出 Response 对象（含元数据）

    不绑死任何输出通道。
    GUI/Notification/TTS 都可以消费 Response。
    """

    def render(self, event) -> Response:
        """把 TaskEvent 渲染为 Response"""
        from brain.task import TaskEventType

        # 如果是原生 Response（兼容扩展）
        if hasattr(event, 'sentences'):
            return event

        text = getattr(event, 'text', '') or ''
        event_type = getattr(event, 'type', None)

        if event_type is None and isinstance(event, str):
            return Response(text=event)

        if event_type is None:
            return Response(text=str(event)[:200])

        # 按事件类型渲染
        match event_type:
            case TaskEventType.RESPOND:
                # 明确的中间进度——当前语音场景不播报（避免“已规划/正在计算”刷屏）
                # GPT 刀2-C1 规则：仅 FINISH 作为唯一用户语音输出
                return Response(text="")

            case TaskEventType.ASK_CONFIRM:
                return Response(text=text, emotion="informational",
                                interruptible=False, priority=1)

            case TaskEventType.TOOL_BLOCKED:
                return Response(text=text, emotion="warning",
                                interruptible=False, priority=1)

            case TaskEventType.TOOL_FAILED:
                return Response(text=text or "操作执行失败",
                                emotion="apologetic", priority=0)

            case TaskEventType.TOOL_STARTED:
                # 内部进度，不播报（GPT 刀2-C1）
                return Response(text="")

            case TaskEventType.TOOL_FINISHED:
                # 内部进度（工具返回值），不播报（GPT 刀2-C1）——
                # 否则“已规划1个步骤 / 90 / 计算5乘以18（90） / 计算5乘以18（90）”
                # 同结果连续 queue 4 次，造成重复播报
                return Response(text="")

            case TaskEventType.RETRY:
                return Response(text=text or "正在重试...", emotion="neutral",
                                interruptible=True)

            case TaskEventType.WAITING:
                # WAITING 是内部状态循环，不输出
                return Response(text="")

            case TaskEventType.FINISH:
                # Task 结束，text 为空则什么都不输出；非空=唯一用户语音输出
                return Response(text=text)

            case _:
                return Response(text="")  # 未列出的内部事件默认不播报

    def render_to_sentences(self, event, conversation_id: str = "") -> list[Sentence]:
        """
        快捷方法：Event → Response → Sentence[]

        Args:
            event: TaskEvent 或 Response
            conversation_id: 会话 ID

        Returns:
            Sentence 列表，可直接推入 SentenceQueue
        """
        response = self.render(event)
        if response.is_empty():
            return []

        sentences = response.sentences
        result = []
        for i, text in enumerate(sentences):
            result.append(Sentence(
                text=text,
                conversation_id=conversation_id,
                sentence_id=i,
                is_last=(i == len(sentences) - 1),
            ))
        return result


# 全局渲染器单例
_default_renderer = ResponseRenderer()


def render_event(event) -> Response:
    """全局快捷函数"""
    return _default_renderer.render(event)


def render_event_to_sentences(event, conversation_id: str = "") -> list[Sentence]:
    return _default_renderer.render_to_sentences(event, conversation_id)
