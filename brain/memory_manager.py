"""
brain/memory_manager.py — MemoryManager（Phase 2 Memory 接入）

职责：
  - 管理每个 conversation_id 的独立 MemorySession（滑动窗口 8 轮）
  - 构建 Prompt（system + memory context + user input）
  - 追加对话历史
  - 不感知 Provider，不修改 Runtime

流程图：
  Brain Worker
      │
      ▼
  MemoryManager.get_prompt(conversation_id, user_text)
      │
      ▼
  [system_prompt] + [memory history] + [user input]
      │
      ▼
  LLM Provider → reply
      │
      ▼
  MemoryManager.append_turn(conversation_id, user_text, reply)
"""

from brain.memory import ConversationMemory


class MemoryManager:
    """
    Memory 管理器 — 每个 conversation_id 对应独立 MemorySession。

    用法：
        mm = MemoryManager(system_prompt="你是助手")
        prompt = mm.get_prompt("conv1", "你好")
        # 调用 LLM ...
        mm.append_turn("conv1", "你好", "你好！")
    """

    def __init__(self, system_prompt: str = "", max_rounds: int = 8,
                 max_tokens: int = 3000):
        self._system_prompt = system_prompt
        self._max_rounds = max_rounds
        self._max_tokens = max_tokens
        self._sessions: dict[str, ConversationMemory] = {}

    def _get_or_create(self, conversation_id: str) -> ConversationMemory:
        if conversation_id not in self._sessions:
            self._sessions[conversation_id] = ConversationMemory(
                system_prompt=self._system_prompt,
                max_tokens=self._max_tokens,
                max_rounds=self._max_rounds,
            )
        return self._sessions[conversation_id]

    def get_prompt(self, conversation_id: str, user_text: str) -> list[dict]:
        """
        构建 LLM Prompt：
          1. system_prompt
          2. memory context（滑动窗口内容）
          3. 当前 user input

        不修改 memory 状态。
        """
        memory = self._get_or_create(conversation_id)
        context = memory.get_context()
        context.append({"role": "user", "content": user_text})
        return context

    def get_history(self, conversation_id: str) -> list[dict]:
        """返回纯历史（system + 旧 user/assistant 轮次），**不含当前 user**。

        这是 Planner 构造 LLM messages 时用的 context：
            messages = [*get_history(conv_id), {role:"user", content: planner_prompt}]
        （GPT 刀2-C2 复审：让 Planner 的 tools_desc/规划指令不因 history 存在而丢失）
        """
        memory = self._get_or_create(conversation_id)
        return memory.get_context()

    def append_turn(self, conversation_id: str, user_text: str, assistant_reply: str):
        """追加一轮对话到 memory，自动 trim"""
        memory = self._get_or_create(conversation_id)
        memory.add_user(user_text)
        memory.add_assistant(assistant_reply)
        memory.trim()  # 滑动窗口

    def reset(self, conversation_id: str):
        """重置指定会话的 memory"""
        if conversation_id in self._sessions:
            self._sessions[conversation_id].reset()

    def reset_all(self):
        """重置所有会话"""
        for session in self._sessions.values():
            session.reset()
        self._sessions.clear()

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    def get_round_count(self, conversation_id: str) -> int:
        memory = self._sessions.get(conversation_id)
        if memory is None:
            return 0
        return memory.message_count // 2

    def get_messages(self, conversation_id: str) -> list[dict]:
        memory = self._sessions.get(conversation_id)
        if memory is None:
            return []
        return memory.get_context()
