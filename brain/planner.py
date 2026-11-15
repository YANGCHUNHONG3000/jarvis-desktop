"""
brain/planner.py — § Planner

职责：
  1. plan(): 用户输入 + 历史 → 返回 Step 列表
  2. observe(): 上一步执行结果 → 决策（重试/继续/完成）

Planner 只负责决策，不执行 Tool。
Tool 由 Executor 执行，Permission 做安全检查。

架构：
  User Input → Planner.plan() → List[Step]
  Executor.run(step) → result → Planner.observe(step, result) → NextAction
"""
from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any

# ---- new API (v0, author 19:51): Plan data object -------------------------
# 今天唯一的新概念是 Plan。以下为纯增量：不删除、不改旧 Planner/Step/StepStatus、
# 不改 executor/scheduler/任何 import/调用链。旧 API 是 compatibility layer。
from brain.plan import Plan, PlanStep


def plan(goal: str) -> Plan:
    """v0 纯函数：goal → Plan。

    刻意硬编码（验证的是 Plan 数据结构是否值得存在，不是算法先不先进）。
    可扩展为查表/规则/LLM，但那是 Plan 证明有价值以后的事。
    """
    if goal == "write_report":
        return Plan(
            goal=goal,
            steps=[
                PlanStep("think"),
                PlanStep("outline"),
                PlanStep("write"),
                PlanStep("review"),
            ],
        )

    if goal == "summarize_document":
        return Plan(
            goal=goal,
            steps=[
                PlanStep("read"),
                PlanStep("summarize"),
            ],
        )

    raise NotImplementedError(goal)


def describe(plan: Plan) -> list[str]:
    """最小消费者（v0.3 P2）：一个普通组件想"看"这个计划时，会自然写出的样子。

    验证假设：Plan 作为数据对象，比裸 list[dict] 更容易被第二个组件理解/消费。
    如果某天发现这里只剩无意义的解包（比直接读裸 list 并没更清楚），
    那就是 Plan 没证明足够价值——低成本失败，可回滚。
    """
    return [step.name for step in plan.steps]


# ---- M16/A: 工具参数 Schema（fail-closed 校验用） ---------------
# 每个已注册工具必须列出的必需参数。仅收录已知安全工具；未知工具一律拒绝执行。
# Planner 侧快照，与 tools/registry.py 注册表保持一致（新增工具需在此同步）。
_REQUIRED_ARGS: dict[str, list[str]] = {
    "reminder": ["text"],   # set_reminder 必需 text；when 可选
    "notes.add_note": ["text"],  # B：本地笔记，必需逐字保存的 text
    "calculator.evaluate": ["expression"],  # 第三个真实工具（GPT 定顺序），必需 expression
    "memory.remember": ["text"],  # 第 4 个真实工具（Story-002 长期记忆），必需逐字保存的 text
    "memory.recall": ["query"],  # M17 读取闭环：只读检索已保存事实
    "affairs.query": [],  # 个人事务/提醒统一真实状态查询
    "skills.list": [],  # 只读列举已安装工作流
    "skills.run": ["skill_name"],  # 具体 Skill 参数在下方按名称 fail-closed 校验
    "weather": ["city"],
    "browser": [],  # url/query 二选一，见 _parse_steps 的条件校验
    "windows": ["action", "app_name"],
    "clipboard": ["action"],
    "filesystem": ["action", "path"],
    "powershell": ["command"],
    "adb": ["action"],
}


class StepStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class NextAction(Enum):
    CONTINUE = "continue"       # 继续下一步
    RETRY = "retry"             # 重试当前步骤
    INSERT = "insert"           # 在当前位置插入新步骤
    FINISH = "finish"           # 完成
    FAIL = "fail"               # 失败终止
    WAIT_CONFIRM = "wait_confirm"  # 等待用户确认


@dataclass
class Step:
    """单个执行步骤"""
    tool: str                    # Tool 名称
    args: dict = field(default_factory=dict)  # 执行参数
    description: str = ""        # 步骤描述（供 LLM 日志用）
    status: StepStatus = StepStatus.PENDING
    result: Any = None
    retry_count: int = 0
    max_retries: int = 2
    error: str = ""
    # Runtime 注入的执行幂等键，不由 LLM 控制。
    source_task_id: str = ""


class Planner:
    """
    规划器 — 把用户输入拆成可执行的 Tool 步骤序列。

    使用 LLM（DeepSeek Flash）做语义理解，把自然语言映射到 Tool 调用。
    如果无法映射（如用户只说"你好"），返回空步骤列表，走纯对话。
    """

    def __init__(self, llm_provider=None):
        self._provider = llm_provider
        self._max_retries = 2
        self._last_input = ""  # 保存上一次用户输入（供纯对话 LLM 用）
        self._last_rejection = None  # A：最近一次 fail-closed 拒绝原因

    def plan(self, user_input: str, history: list[dict], tools_desc: str) -> list[Step]:
        """
        用户输入 → 步骤列表

        Args:
            user_input: 用户说的话
            history: 对话历史（MemorySession 格式）
            tools_desc: 可用工具描述文本

        Returns:
            步骤列表。空列表 = 纯对话，不需要调工具。
        """
        self._last_input = user_input
        # 注意：不把 history 存到 self（M16 多任务共享 Planner 实例，存实例会串会话，
        # 见 GPT 刀2-C2 复审 B 点）。history 作为方法局部变量显式传给 _call_llm。

        if not self._needs_tool(user_input, tools_desc):
            return []

        prompt = self._build_plan_prompt(user_input, tools_desc)
        reply = self._call_llm(prompt, history)

        steps = self._parse_steps(reply)
        return steps

    def observe(self, step: Step, result: Any) -> tuple[NextAction, Step | None]:
        """
        观察上一步结果 → 决策

        Args:
            step: 已执行的步骤
            result: 执行结果（ExecutorResult 或原始字符串）

        Returns:
            (NextAction, 可选的插入步骤)
            - CONTINUE, None: 继续执行计划中的下一步
            - RETRY, None: 重试 step（retry_count+1）
            - INSERT, new_step: 在当前位置插入新步骤
            - FINISH, None: 任务完成
            - FAIL, None: 失败终止
        """
        # 判断是否失败：接受 ExecutorResult 对象或字符串
        is_error = False
        error_msg = ""
        if hasattr(result, 'success'):
            # ExecutorResult 对象
            is_error = not result.success
            error_msg = str(result.error) if result.error else str(result)
        else:
            # 原始字符串
            is_error = result is None or str(result).startswith("Error")
            error_msg = str(result) if result else "Unknown error"

        if is_error:
            step.error = error_msg
            if step.retry_count < step.max_retries:
                step.retry_count += 1
                return NextAction.RETRY, None
            return NextAction.FAIL, None

        step.status = StepStatus.SUCCESS
        step.result = result

        # 默认继续
        return NextAction.CONTINUE, None

    def _needs_tool(self, user_input: str, tools_desc: str) -> bool:
        """快速判断是否需要调 Tool（减少无用 LLM 调用）。

        这里只做高精度召回，不把所有含“天气”的闲聊都强制送 Planner。
        """
        text = (user_input or "").lower().strip()

        # 已知路由缺口："今天天气怎么样" 以前既不含“查/搜索”，也不含其他
        # action keyword，错误走纯聊天。只补明确的天气查询表达，避免把
        # “今天天气不错”这种陈述句误判成工具调用。
        weather_query_markers = (
            "天气怎么样", "天气怎样", "天气如何", "天气预报",
            "多少度", "几度", "会下雨", "会下雪", "下不下雨",
            "weather", "forecast",
        )
        if any(marker in text for marker in weather_query_markers):
            return True

        # 长期记忆问法不一定包含“记得/查找”。Story-003 真机暴露：
        # “我有什么关于整理桌面的事项”被误送纯聊天，模型只能凭空回答。
        recall_query_markers = (
            "有什么关于", "有哪些关于", "我有什么事项", "我的事项",
            "之前记下", "以前记下", "保存过什么", "记录过什么",
        )
        if any(marker in text for marker in recall_query_markers):
            return True

        affairs_query_markers = (
            "有什么要做", "有哪些要做", "有什么事", "有哪些事",
            "有什么事项", "有哪些事项", "我的待办", "待办事项",
            "设置了吗", "设好了吗", "成功了吗", "记下来了吗",
            "有没有设置", "是否设置", "刚才设置", "刚才那个提醒",
        )
        if any(marker in text for marker in affairs_query_markers):
            return True

        # 用户常在上一轮只补充时间。让 Planner 结合会话历史判断是否应调用
        # reminder；无相关上下文时它仍可 fail-closed 返回 NO_TOOLS。
        if re.fullmatch(
            r"\s*(?:再?过?\s*)?[0-9一二两三四五六七八九十百]+\s*"
            r"(?:秒|分钟|小时|天|日)(?:后|之后|以后)\s*[。！？]?\s*",
            text,
        ):
            return True

        action_keywords = [
            "打开", "关闭", "搜索", "复制", "粘贴", "截图", "下载",
            "列出", "读取", "写入", "执行", "运行", "查", "找",
            "open", "close", "search", "copy", "paste", "run",
            "提醒", "设置", "预定", "订", "记", "提醒我", "设个",
            "保存", "存", "叫", "笔记", "记住", "记下", "记一笔",
            "记得", "记住我", "我叫", "我是", "我喜欢", "我住在", "我的",
            "todo", "remind", "set", "add", "create", "note",  # reminder + note 意图
            "remember", "memory",  # memory 意图（长期记忆）
            "技能", "工作流", "skill", "workflow",
            "算", "计算", "多少", "乘法", "除法", "calc", "multiply",
            "乘", "乘以", "除", "除以", "等于", "等于几",  # calculator 意图（中文运算词）
        ]
        for kw in action_keywords:
            if kw in text:
                return True
        return False

    def _build_plan_prompt(self, user_input: str, tools_desc: str) -> str:
        return f"""你是一个任务规划器。判断用户需求是否需要调用工具。
如果不需要（如打招呼、闲聊），回复: NO_TOOLS
用户询问“我有什么要做的/有哪些待办/刚才设置成功了吗/某个提醒是否存在”时，
必须调用 affairs.query，并把用户原问题放进 query；真实状态不能根据聊天历史猜测。
用户给出明确事项与明确时间并要求提醒时，必须调用 reminder；不能只在聊天里口头询问确认。
若用户同时要求“保存/记下”与“提醒/通知”，应优先匹配 personal_affairs 技能，
返回 skills.run；只有缺少事项内容或明确时间时才回复 NO_TOOLS 要求澄清。
其他意图冲突、无法唯一确定时，回复: NO_TOOLS（要求澄清），不要猜测执行。

如果需要，返回 JSON 步骤列表，格式：
[
  {{"tool": "tool_name", "args": {{"key": "value"}}, "description": "步骤描述"}}
]

可用工具：
{tools_desc}

用户说：{user_input}

只返回 JSON 或 NO_TOOLS，不要多余内容。"""

    def _call_llm(self, prompt: str, history: list | None = None) -> str:
        """调用 LLM 获取规划结果。

        history: 纯对话历史（MemoryManager 的 context，含 system+旧轮次，不含当前 user）。
        chat_stream(conversation, text=prompt) 会拼 [*history, {user: prompt}]，
        因此 prompt（含 tools_desc/规划指令）绝不会丢。无历史则只发 prompt。
        """
        from llm.deepseek import DeepSeekProvider
        provider = self._provider or DeepSeekProvider()
        full = ""
        for delta in provider.chat_stream(history or [], prompt):
            full += delta
        return full.strip()

    def _parse_steps(self, reply: str) -> list[Step]:
        """解析 LLM 返回的 JSON → Step 列表（M16/A：fail-closed）

        ⚠️ fail-closed 语义（GPT 裁定 A 的硬指标）：
          - 任何一步 未知工具/缺必需参数/JSON 格式错误/非列表 → 拒绝【整个计划】
            （返回 []，不执行任何未授权/不完整步骤，避免零件误执行）。
          - 拒绝原因记录到 self._last_rejection 供测试/诊断。
        """
        import json
        import re

        self._last_rejection = None

        if reply == "NO_TOOLS":
            return []

        # 尝试提取 JSON 数组
        match = re.search(r'\[.*\]', reply, re.DOTALL)
        if not match:
            self._last_rejection = {"type": "not_json", "detail": reply[:80]}
            return []

        try:
            data = json.loads(match.group())
        except json.JSONDecodeError as e:
            self._last_rejection = {"type": "json_error", "detail": str(e)}
            return []

        if not isinstance(data, list):
            self._last_rejection = {"type": "not_list", "detail": type(data).__name__}
            return []

        steps: list[Step] = []
        for item in data:
            if not isinstance(item, dict) or "tool" not in item:
                self._last_rejection = {"type": "malformed_step", "detail": str(item)[:80]}
                return []
            tool = item["tool"]
            # fail-closed：必须是已收录 schema 的工具（未授权工具一律拒绝）
            if tool not in _REQUIRED_ARGS:
                self._last_rejection = {"type": "unknown_tool", "detail": tool}
                return []
            args = item.get("args", {})
            if not isinstance(args, dict):
                self._last_rejection = {"type": "args_not_dict", "detail": tool}
                return []
            missing = [k for k in _REQUIRED_ARGS[tool] if k not in args]
            if missing:
                self._last_rejection = {
                    "type": "missing_arg", "detail": f"{tool} missing {missing}"}
                return []

            # 条件必需参数：browser 必须至少有 url/query 之一。空参数旧实现会被
            # Tool 当作“用法提示”字符串返回，Executor 却认为 success=True。这里在
            # Planner 边界直接 fail-closed。
            if tool == "browser" and not (args.get("url") or args.get("query")):
                self._last_rejection = {
                    "type": "missing_arg", "detail": "browser requires url or query"}
                return []

            if tool == "skills.run":
                if args.get("skill_name") == "personal_affairs":
                    missing_skill = [
                        key for key in ("text", "when") if not args.get(key)
                    ]
                    if missing_skill:
                        self._last_rejection = {
                            "type": "missing_arg",
                            "detail": f"personal_affairs input missing {missing_skill}",
                        }
                        return []

            steps.append(Step(
                tool=tool,
                args=args,
                description=item.get("description", ""),
            ))
        return steps

    def finish_message(self, steps: list[Step], history: list | None = None) -> str:
        """根据执行结果生成最终回复文本

        如果 steps 为空（纯对话），调用 LLM 生成闲聊回复。
        history: 纯对话历史（MemoryManager context，不含当前 user），作为方法局部变量
        传给 _call_llm，不存 self（GPT 刀2-C2 复审 B：防多任务串会话）。
        """
        if not steps:
            # 纯对话 — 走 LLM 闲聊
            prompt = (
                self._build_chat_prompt()
            )
            import logging
            logging.getLogger("brain").info(f"Planner finish_message calling LLM with prompt...")
            reply = self._call_llm(prompt, history)
            logging.getLogger("brain").info(f"Planner finish_message got reply: {reply}")
            # Voice Runtime 已进入 PROCESSING 后必须得到可见终态。若 Provider 合法
            # 结束但 content 为空，旧行为会产出空 FINISH → 无 Sentence/TTS 事件，
            # Controller 只能等 30s watchdog。这里给出明确、可播报的失败兜底。
            if not (reply or "").strip():
                return "我没有生成有效回复，请再说一次。"
            # Tool 成功陈述的代码级硬门。Prompt 只是行为引导，不能充当事实
            # 证明；纯聊天路径没有本轮 Tool result，任何“已执行”措辞都必须
            # 被降级为可验证的状态查询。
            unverified_success = re.search(
                r"(?:已经|已|为您|替您).{0,8}(?:设置|设好|记下|保存|完成|安排)"
                r"|我.{0,3}(?:设置|设好|记下|记住|保存|完成|安排).{0,3}(?:了|好)"
                r"|(?:到时候|届时|到点).{0,8}(?:提醒|通知|叫您)",
                reply,
            )
            if unverified_success:
                return "我不能只凭对话确认操作已经完成。请让我查询真实的个人事务记录。"
            return reply

        success = [s for s in steps if s.status == StepStatus.SUCCESS]
        failed = [s for s in steps if s.status == StepStatus.FAILED]

        if not success and not failed:
            return ""

        parts = []
        for s in success:
            # Read-model Tools already return grounded, user-facing language.
            # Wrapping that text in the LLM's step description and truncating it
            # to 100 characters previously hid the newest affairs while reading
            # old test records and internal labels aloud.
            if s.tool == "affairs.query" and s.result is not None:
                return str(s.result)
            if s.description:
                result = str(s.result)[:100]
                parts.append(f"{s.description}（{result}）")
        for s in failed:
            parts.append(f"{s.description} 失败: {s.error}")

        return "；".join(parts) if parts else ""

    def _build_chat_prompt(self) -> str:
        user_input = self._last_input
        # 不再硬限“50字以内” —— 那会把长内容（讲故事/背诵/详述）截断成人工智障。
        # 长度由模型结合请求类型自行判断（与 SYSTEM_PROMPT 的软引导一致）。
        return f"""你是一个语音助手，名叫贾维斯。
请根据用户输入给出自然合适的回复：
- 若只是寒暄、确认、简单事实或短问题，请简短口语化回答。
- 你不能直接观察 Tool 是否执行。只有本轮收到真实 Tool 成功结果，才能说
  “已经记下”“已经设置提醒”“已经完成”。纯聊天时不得根据上下文假装操作成功；
  应明确说尚未执行，并请用户给出一条完整指令。
- 若用户要求讲故事、背诵全文、详细说明、完整介绍、深入分析、\n  分步骤教学或解释复杂问题，请完整输出整个内容：不要只给开头、\n  不要只给摘要、不要为了简短而截断，也不要半路问用户是否继续。

用户说：{user_input}

回复：""".strip()
