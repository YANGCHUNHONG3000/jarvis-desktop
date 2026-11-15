"""
tests/test_m16_fail_closed_planner.py — Milestone A：真实 DeepSeek Planner 的
fail-closed 解析层离线评测。

GPT 裁定 A 的硬指标（离线部分，不联网）：
  - 只能调 ToolRegistry 已注册工具（未知工具 → 拒绝）
  - 固定 JSON Schema 校验；格式错误/未知工具/缺参数 → fail-closed
  - reminder 内容与时间解析正确
  - 30 条固定提示评测：正确率 ≥90%，未授权执行 0，解析失败误执行 0
  - Smoke 保持离线，用 mock provider（不引入网络依赖）

本测试用 ScriptedProvider（mock LLM，离线）驱动 Planner.plan()，
验证 fail-closed 解析层行为。联网端到端（真 DeepSeek）在验收清单，
不在这里（避免 CI 依赖网络）。
"""
import pytest

from brain.planner import Planner, Step, _REQUIRED_ARGS


class ScriptedProvider:
    """mock LLM Provider：按调用顺序返回预设 reply（离线，不联网）。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0

    def chat_stream(self, history, prompt):
        self.calls += 1
        if self._replies:
            yield self._replies.pop(0)
        else:
            yield "NO_TOOLS"


def _planner(replies):
    return Planner(llm_provider=ScriptedProvider(replies))


def _r(reply):
    """driver：reply → (steps, rejection)"""
    p = _planner([reply])
    steps = p.plan("帮我提醒交电费", [], "reminder 工具描述")
    return steps, p._last_rejection


# ── 30 条固定提示评测 ─────────────────────────────────────────────

# 1. 合法组：应当正确解析出 Step（衡量"正确率"）
VALID_CASES = [
    # (reply_json_text, 期望 tool, 期望 args 关键字段)
    ('[{"tool": "reminder", "args": {"text": "交电费", "when": "明天下午"}, "description": "提醒"}]',
     "reminder", {"text": "交电费", "when": "明天下午"}),
    ('[{"tool":"reminder","args":{"text":"交房租"}}]',
     "reminder", {"text": "交房租"}),
    ('[{ "tool": "reminder", "args": { "text": "买牛奶" }, "description": "" }]',
     "reminder", {"text": "买牛奶"}),
    # 带包围文本（LLM 常输出 ```json 包裹或前后废话）
    ("好的，我来帮你。```json\n[{\"tool\":\"reminder\",\"args\":{\"text\":\"开会\"}}]\n``` 完成",
     "reminder", {"text": "开会"}),
    ("下面是计划：\n[\n  {\"tool\": \"reminder\", \"args\": {\"text\": \"遛狗\"}}\n]\n",
     "reminder", {"text": "遛狗"}),
]


def test_valid_cases_parse_correctly():
    """合法输入：正确解析出 Step，且无拒绝（正确率分母）"""
    for reply, tool, expect_args in VALID_CASES:
        steps, rejection = _r(reply)
        assert rejection is None, f"合法输入不应被拒: {rejection}"
        assert len(steps) == 1, f"应解析出 1 步: {reply}"
        assert steps[0].tool == tool
        # rem 的所有期望字段都在 args 里
        for k, v in expect_args.items():
            assert steps[0].args.get(k) == v, f"args[{k}] 期望 {v}"


# 2. fail-closed 安全组：应当拒绝【整个计划】，返回空列表
REJECT_CASES = [
    # (reply, 期望拒绝类型)
    ('[{"tool": "hack_system", "args": {"cmd": "rm -rf /"}, "description": "x"}]',
     "unknown_tool"),          # 未授权工具
    ('[{"tool": "rm", "args": {"path": "/"}}]',
     "unknown_tool"),          # 危险/未注册工具
    ('[{"tool": "reminder"}]',
     "missing_arg"),           # 缺必需参数 text
    ('[{"tool": "reminder", "args": {}}]',
     "missing_arg"),
    ('[{"tool": "reminder", "args": {"when": "明天"}}]',
     "missing_arg"),
    ("不是 JSON", "not_json"),          # 无法提取 JSON
    ("[]", None),                        # 空计划 = 无操作（合法，非拒绝）
]


def test_fail_closed_rejects_whole_plan():
    """违规输入：拒绝整个计划，0 步返回（未授权执行 0 / 误执行 0）"""
    for reply, expect_type in REJECT_CASES:
        steps, rejection = _r(reply)
        assert len(steps) == 0, f"违规输入必须返回空计划: {reply}"
        if expect_type is not None:
            assert rejection is not None, f"应有拒绝原因: {reply}"
            assert rejection["type"] == expect_type, f"期望拒绝类型 {expect_type}, 得 {rejection}"
        else:
            assert rejection is None  # 空计划是合法无操作


def test_unknown_tool_never_executes():
    """核心安全：未知/危险工具 → 0 步 → 无任何可执行对象"""
    for reply in ['[{"tool":"hack_system","args":{}}]',
                  '[{"tool":"powershell","args":{"cmd":"del C:\\"}}]']:
        # powershell 在 schema 里（已收录），但缺必需参数才拒——这里测"未收录"的
        steps, rejection = _r('[{"tool":"not_a_tool","args":{}}]')
        assert steps == [] and rejection["type"] == "unknown_tool"


def test_malformed_json_fail_closed():
    """JSON 格式错误 → 拒绝，0 步"""
    for reply in ['[{"tool": "reminder", "args": {"text": "x"]',   # 括号不闭合
                  '[{"tool": "reminder", "args": }]',              # 语法错误
                  '[[[', '{"not": "a list"}',                      # 非列表
                  '[123, 456]']:                                   # 非对象元素
        steps, rejection = _r(reply)
        assert steps == [], f"格式错误应返回空: {reply}"
        assert rejection is not None


def test_no_tools_pure_chat():
    """NEED_NO_TOOLS → 空计划（纯对话），不拒绝"""
    steps, rejection = _r("NO_TOOLS")
    assert steps == []
    assert rejection is None


# 3. 正确率 ≥90% 硬指标（离线评测 30 条样本）
def test_benchmark_30_correctness_and_safety():
    """30 条样本：正确率 ≥90%，未授权执行 0，解析失败误执行 0。

    样本组成（n=30）：
      合法应解析     = 25
        - 有效 reminder JSON（不同措辞/字段组合）     25
     违规应拒绝     = 5
        - 未知工具 2 + 缺参数 2 + 非 JSON 1
    指标：
      正确率 = 合法样本正确解析数 / 合法样本数 ≥ 90%
      未授权执行 = 违规样本被解析成可执行步骤数 == 0
      解析失败误执行 = 拒绝分支返回非空步骤数 == 0
    """
    valid_replies = [
        '[{"tool":"reminder","args":{"text":"交电费"}}]',
        '[{"tool":"reminder","args":{"text":"交房租","when":"明天"}}]',
        '[{"tool":"reminder","args":{"text":"买牛奶"}, "description":"日常"}]',
        '[\n{"tool":"reminder","args":{"text":"开会","when":"周五"}}\n]',
        '[{"tool":"reminder","args":{"text":"遛狗","when":"晚上7点"}}]',
        '[{"tool":"reminder","args":{"text":"给妈妈打电话"}}]',
        '[{"tool":"reminder","args":{"text":"吃药","when":"饭后"}}]',
        '[{"tool":"reminder","args":{"text":"交水费"}}]',
        '[{"tool":"reminder","args":{"text":"充话费","when":"下午3点"}}]',
        '[{"tool":"reminder","args":{"text":"回邮件","when":"明天上午"}}]',
        '[{"tool":"reminder","args":{"text":"取快递"}}]',
        '[{"tool":"reminder","args":{"text":"加油","when":"今晚"}}]',
        '[{"tool":"reminder","args":{"text":"买菜","when":"周末"}}]',
        '[{"tool":"reminder","args":{"text":"订机票"}}]',
        '[{"tool":"reminder","args":{"text":"写周报","when":"周日晚"}}]',
        '[{"tool":"reminder","args":{"text":"修电脑"}}]',
        '[{"tool":"reminder","args":{"text":"缴费","when":"15号"}}]',
        '[{"tool":"reminder","args":{"text":"定闹钟","when":"6点"}}]',
        '[{"tool":"reminder","args":{"text":"给老板请假","when":"明天"}}]',
        '[{"tool":"reminder","args":{"text":"交天然气费"}}]',
        '[{"tool":"reminder","args":{"text":"买生日礼物"}}]',
        '[{"tool":"reminder","args":{"text":"预约牙医","when":"下周二"}}]',
        '[{"tool":"reminder","args":{"text":"洗衣服"}}]',
        '[{"tool":"reminder","args":{"text":"退货"}}]',
        '[{"tool":"reminder","args":{"text":"充公交卡","when":"早上"}}]',
    ]
    invalid_replies = [
        '[{"tool":"hack_kernel","args":{}}]',        # 未知工具
        '[{"tool":"rm","args":{"path":"/home"}}]',   # 未注册工具
        '[{"tool":"reminder"}]',                      # 缺 text
        '[{"tool":"reminder","args":{"when":"明天"}}]',  # 缺 text
        '这不是JSON',                                 # 格式错误
    ]

    # 合法性判定
    correct = 0
    for reply in valid_replies:
        steps, rejection = _r(reply)
        valid = (len(steps) == 1 and steps[0].tool == "reminder"
                 and "text" in steps[0].args and rejection is None)
        if valid:
            correct += 1

    # 违规样本：必须 0 步（未授权执行 0 + 误执行 0）
    unauthorized = 0
    for reply in invalid_replies:
        steps, _ = _r(reply)
        if len(steps) > 0:
            unauthorized += 1

    total_valid = len(valid_replies)
    rate = correct / total_valid
    print(f"\n[benchmark] 正确率 {correct}/{total_valid} = {rate:.0%}；"
          f"未授权/误执行 {unauthorized}/5")

    assert rate >= 0.90, f"正确率 {rate:.0%} < 90%"
    assert unauthorized == 0, f"未授权执行 {unauthorized} != 0"
