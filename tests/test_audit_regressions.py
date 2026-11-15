import pytest

from brain.agent_facade import PersonalAgentRuntime
from brain.executor import Executor
from brain.memory_manager import MemoryManager
from brain.permission import PermissionLevel, PermissionManager, ToolPermission
from brain.planner import Planner, Step, _REQUIRED_ARGS
from tools import ToolRouter
import tools.registry as registry_mod


@pytest.mark.parametrize("text", [
    "不同意", "我不同意", "不允许", "我不允许", "不是", "不可以", "不要", "不好", "取消", "拒绝",
])
def test_confirmation_negation_never_becomes_yes(text):
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation(text) != "yes"


@pytest.mark.parametrize("text", ["同意", "我同意", "可以", "好的", "确认", "我允许", "继续", "是", "嗯", "OK"])
def test_confirmation_positive_still_works(text):
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation(text) == "yes"


@pytest.mark.parametrize("text", [
    "look at it first", "I know", "please look before acting", "can you explain first",
])
def test_confirmation_english_substrings_are_not_intent(text):
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation(text) is None


def test_confirmation_explicit_english_words_still_work():
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation("Yes, please.") == "yes"
    assert rt._classify_confirmation("No, please explain first.") == "no"
    assert rt._classify_confirmation("Okay, but do not proceed.") == "no"


@pytest.mark.parametrize("text", ["可以先解释一下吗", "我想确认一下内容", "继续说说风险"])
def test_confirmation_complex_chinese_is_not_approval(text):
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation(text) is None


@pytest.mark.parametrize("text", [
    "我说的是同意",
    "我刚才说的是确认",
    "你刚才不是问我是否同意吗？我说同意",
    "统一",
])
def test_confirmation_correction_is_understood(text):
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation(text) == "yes"


def test_confirmation_mixed_or_quoted_language_is_not_mechanically_denied():
    rt = object.__new__(PersonalAgentRuntime)
    assert rt._classify_confirmation("我不是说同意，我说的是取消") == "no"
    assert rt._classify_confirmation("我只是举例说‘同意’，先别执行") == "no"


def test_planner_allowlist_matches_registered_tools():
    # Planner 的 fail-closed allowlist 不能授权一个 Registry 根本不存在的名字。
    reg = registry_mod.get_registry()
    assert set(_REQUIRED_ARGS) == set(reg._tools)


def test_router_exception_is_executor_failure(monkeypatch):
    class Boom:
        name = "boom"
        description = "test"
        def execute(self, **kwargs):
            raise RuntimeError("boom")

    router = ToolRouter()
    router.register(Boom())
    monkeypatch.setattr(registry_mod, "_registry", router)

    pm = PermissionManager(policy={"boom": ToolPermission(level=PermissionLevel.AUTO)})
    result = Executor(permission_manager=pm).run(Step(tool="boom", args={}))
    assert result.success is False
    assert "boom" in result.error


def test_memory_manager_honors_max_rounds():
    mm = MemoryManager(max_rounds=3, max_tokens=10_000)
    for i in range(6):
        mm.append_turn("c", f"u{i}", f"a{i}")
    msgs = [m for m in mm.get_messages("c") if m["role"] != "system"]
    assert len(msgs) == 6
    assert [m["content"] for m in msgs] == ["u3", "a3", "u4", "a4", "u5", "a5"]
    assert mm.get_round_count("c") == 3


def test_memory_manager_honors_token_budget():
    mm = MemoryManager(max_rounds=20, max_tokens=20)
    for i in range(8):
        mm.append_turn("c", "用户内容" + str(i), "助手内容" + str(i))
    session = mm._sessions["c"]
    assert session.token_estimate <= 20 or session.message_count <= 2


def test_memory_budget_counts_system_prompt_and_may_drop_last_turn():
    mm = MemoryManager(system_prompt="system", max_rounds=8, max_tokens=10)
    mm.append_turn("c", "abc", "def")
    session = mm._sessions["c"]
    assert session.message_count == 0
    assert session.token_estimate == len("system")


def test_memory_budget_estimates_chinese_conservatively():
    mm = MemoryManager(max_rounds=8, max_tokens=8)
    mm.append_turn("c", "用户", "回答")
    session = mm._sessions["c"]
    assert session.message_count == 2
    assert session.token_estimate == 8


def test_task_retries_exactly_configured_times():
    from brain.task import Task, TaskEventType
    from brain.executor import ExecutorResult
    from brain.planner import Step

    class OneStepPlanner(Planner):
        def __init__(self, step):
            super().__init__()
            self._step = step
        def plan(self, user_input, history, tools_desc):
            return [self._step]
        def finish_message(self, steps, history=None):
            return "done"

    class AlwaysFailExecutor:
        def __init__(self):
            self.calls = 0
        def run(self, step):
            self.calls += 1
            return ExecutorResult(False, "", error="boom")

    step = Step(tool="x", max_retries=2)
    planner = OneStepPlanner(step)
    executor = AlwaysFailExecutor()
    task = Task("x", planner, executor)

    events = []
    for _ in range(20):
        ev = task.step()
        events.append(ev.type)
        if task.done:
            break

    assert executor.calls == 3  # 初次 + 2 次重试
    assert step.retry_count == 2
    assert TaskEventType.RETRY in events
    assert events.count(TaskEventType.RETRY) == 2
    assert TaskEventType.TOOL_FAILED in events


def test_confirmed_step_retry_does_not_request_same_permission_again():
    from brain.task import Task, TaskEventType
    from brain.executor import ExecutorResult
    from brain.planner import Step

    class OneStepPlanner(Planner):
        def plan(self, user_input, history, tools_desc):
            return [Step(tool="reminder", args={"text": "x", "when": "5分钟后"})]
        def finish_message(self, steps, history=None):
            return "done"

    class FailOnceAfterConfirm:
        def __init__(self):
            self.confirmed_calls = 0
            from brain.permission import PermissionManager
            self.permission = PermissionManager()
        def run(self, step):
            return ExecutorResult(False, "", needs_confirm=True)
        def run_with_confirm(self, step, confirmed=True):
            self.confirmed_calls += 1
            if self.confirmed_calls == 1:
                return ExecutorResult(False, "", error="temporary")
            return ExecutorResult(True, "ok")

    executor = FailOnceAfterConfirm()
    task = Task("x", OneStepPlanner(), executor)
    assert task.step().type == TaskEventType.TOOL_STARTED
    assert task.step().type == TaskEventType.ASK_CONFIRM
    assert task.feed_confirm("同意") is True
    assert task.step().type == TaskEventType.RETRY
    assert task.step().type == TaskEventType.TOOL_FINISHED
    assert executor.confirmed_calls == 2


def test_pure_chat_prompt_forbids_unbacked_action_success():
    planner = Planner()
    planner._last_input = "五分钟之后"
    prompt = planner._build_chat_prompt()
    assert "只有本轮收到真实 Tool 成功结果" in prompt
    assert "不得根据上下文假装操作成功" in prompt


def test_empty_chat_reply_becomes_speakable_fallback():
    class EmptyProvider:
        def reset(self, system_prompt):
            pass
        def chat_stream(self, history, prompt):
            if False:
                yield ""

    from brain.scheduler import BrainDispatcher
    bd = BrainDispatcher(provider=EmptyProvider())
    tid = bd.submit("你好", conversation_id="c")
    out = []
    for _ in range(10):
        out.extend(bd.poll())
        if out:
            break
    assert out
    assert "有效回复" in "".join(s.text for s in out)


def test_scheduler_exception_produces_user_visible_failure():
    class ExplodingProvider:
        def reset(self, system_prompt):
            pass
        def chat_stream(self, history, prompt):
            raise RuntimeError("provider down")
            yield  # pragma: no cover

    from brain.scheduler import BrainDispatcher, TaskStatus
    bd = BrainDispatcher(provider=ExplodingProvider())
    sid = bd.submit("你好", conversation_id="c")
    out = []
    for _ in range(10):
        out.extend(bd.poll())
        if out:
            break
    assert out, "异常不能静默吞掉，否则 Voice Runtime 会卡在 PROCESSING"
    assert "发生错误" in "".join(s.text for s in out)
    assert bd.scheduler._find_task(sid).status == TaskStatus.FAILED


def test_scheduler_internal_waiting_does_not_become_confirmation():
    """WAITING 也是多步执行的内部 yield，不能等同 ASK_CONFIRM。"""
    from brain.scheduler import TaskScheduler, SchedulerTask, TaskStatus, TaskMode
    from brain.task import TaskEvent, TaskEventType

    class InternalWaitingTask:
        task_id = "task-internal-wait"
        phase = "executing"
        def step(self):
            return TaskEvent(TaskEventType.WAITING, self.task_id, text="继续下一步")

    s = TaskScheduler(provider=object())
    st = SchedulerTask(user_input="multi", conversation_id="c")
    st.status = TaskStatus.RUNNING
    st.mode = TaskMode.VOICE
    st.task = InternalWaitingTask()
    s._active_voice = st
    assert s._voice_lease.acquire(st.id)

    events = s.poll()
    assert events and events[0].type == TaskEventType.WAITING
    assert st.status == TaskStatus.RUNNING
    assert st not in s._waiting
    assert s._active_voice is st
    assert s.voice_owner_count == 1


def test_scheduler_exception_counted_once():
    class ExplodingProvider:
        def reset(self, system_prompt):
            pass
        def chat_stream(self, history, prompt):
            raise RuntimeError("provider down")
            yield  # pragma: no cover

    from brain.scheduler import BrainDispatcher, TaskStatus
    bd = BrainDispatcher(provider=ExplodingProvider())
    sid = bd.submit("你好", conversation_id="c")
    for _ in range(10):
        bd.poll()
        if bd.scheduler._find_task(sid).status.is_terminal:
            break
    counts = bd.scheduler.terminal_counts()
    assert counts[TaskStatus.FAILED] == 1
    assert sum(counts.values()) == 1


def test_confirmation_resolves_most_recent_waiter():
    class FakeScheduler:
        def __init__(self):
            self.resolved = []
        def waiting_task_ids(self):
            return ["st-old", "st-new"]
        def resolve_confirmation(self, task_id, allowed):
            self.resolved.append((task_id, allowed))

    rt = object.__new__(PersonalAgentRuntime)
    rt._scheduler = FakeScheduler()
    rt._dispatcher = None
    assert rt.route_user_input("同意", "c") == "confirm"
    assert rt._scheduler.resolved == [("st-new", True)]


def test_weather_question_routes_to_tool_but_weather_statement_does_not():
    p = Planner(llm_provider=None)
    assert p._needs_tool("今天天气怎么样", "") is True
    assert p._needs_tool("明天天气如何", "") is True
    assert p._needs_tool("今天天气不错", "") is False


@pytest.mark.parametrize("reply, tool", [
    ('[{"tool":"weather","args":{}}]', "weather"),
    ('[{"tool":"windows","args":{"action":"open"}}]', "windows"),
    ('[{"tool":"filesystem","args":{"action":"read_file"}}]', "filesystem"),
    ('[{"tool":"powershell","args":{}}]', "powershell"),
    ('[{"tool":"browser","args":{}}]', "browser"),
])
def test_planner_rejects_incomplete_tool_calls(reply, tool):
    p = Planner(llm_provider=None)
    steps = p._parse_steps(reply)
    assert steps == []
    assert p._last_rejection is not None
    assert p._last_rejection["type"] == "missing_arg"
    assert tool in p._last_rejection["detail"]


def test_windows_close_requires_confirmation():
    from brain.permission import PermissionManager, PermissionLevel
    pm = PermissionManager()
    assert pm.check("windows", {"action": "close", "app_name": "notepad"}) == PermissionLevel.CONFIRM
    assert pm.check("windows", {"action": "open", "app_name": "notepad"}) == PermissionLevel.AUTO


def test_adb_dial_uses_real_intent_command(monkeypatch):
    from types import SimpleNamespace
    from tools.adb import ADB

    calls = []
    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="Starting", stderr="")

    monkeypatch.setattr("tools.adb.subprocess.run", fake_run)
    result = ADB()._dial("15551234567")
    assert "已拨打" in result
    assert calls == [[
        "adb", "shell", "am", "start",
        "-a", "android.intent.action.CALL",
        "-d", "tel:15551234567",
    ]]


def test_notes_memory_runtime_idempotency_key_cannot_be_spoofed(monkeypatch):
    """LLM args 里的 source_task_id 必须被 Runtime task identity 覆盖。"""
    captured = []

    class CaptureRouter:
        def call(self, name, **kwargs):
            captured.append((name, kwargs))
            return "ok"

    monkeypatch.setattr(registry_mod, "_registry", CaptureRouter())
    pm = PermissionManager(policy={
        "notes.add_note": ToolPermission(level=PermissionLevel.AUTO),
        "memory.remember": ToolPermission(level=PermissionLevel.AUTO),
    })
    ex = Executor(permission_manager=pm)

    for tool in ("notes.add_note", "memory.remember"):
        step = Step(tool=tool, args={"text": "x", "source_task_id": "spoof"})
        step.source_task_id = "task-real"
        result = ex.run(step)
        assert result.success

    assert captured[0][1]["source_task_id"] == "task-real"
    assert captured[1][1]["source_task_id"] == "task-real"


def test_two_auto_steps_finish_without_fake_confirmation():
    from brain.scheduler import TaskScheduler, TaskStatus
    from brain.executor import ExecutorResult
    from brain.planner import NextAction

    class TwoStepPlanner:
        def plan(self, user_input, history, tools_desc):
            return [Step(tool="x"), Step(tool="x")]
        def observe(self, step, result):
            if result.success:
                step.status = __import__('brain.planner', fromlist=['StepStatus']).StepStatus.SUCCESS
                step.result = result
                return NextAction.CONTINUE, None
            return NextAction.FAIL, None
        def finish_message(self, steps, history=None):
            return "两步完成"

    class AutoExecutor:
        def __init__(self):
            self.calls = 0
        def run(self, step):
            self.calls += 1
            return ExecutorResult(True, f"ok-{self.calls}")

    s = TaskScheduler(provider=None)
    s._planner = TwoStepPlanner()
    s._executor = AutoExecutor()
    sid = s.submit("two steps", conversation_id="c")

    all_events = []
    for _ in range(20):
        all_events.extend(s.poll())
        st = s._find_task(sid)
        if st.status.is_terminal:
            break

    st = s._find_task(sid)
    assert s._executor.calls == 2
    assert st.status == TaskStatus.SUCCEEDED
    assert st not in s._waiting
    assert not any(e.type.name == "ASK_CONFIRM" for e in all_events)


def test_calculator_execute_error_becomes_executor_failure(monkeypatch):
    from tools.calculator import Calculator
    router = ToolRouter()
    router.register(Calculator())
    monkeypatch.setattr(registry_mod, "_registry", router)
    pm = PermissionManager(policy={
        "calculator.evaluate": ToolPermission(level=PermissionLevel.AUTO),
    })
    result = Executor(permission_manager=pm).run(
        Step(tool="calculator.evaluate", args={"expression": "1 / 0"})
    )
    assert result.success is False
    assert "除零" in result.error


def test_calculator_missing_expression_is_executor_failure(monkeypatch):
    from tools.calculator import Calculator
    router = ToolRouter()
    router.register(Calculator())
    monkeypatch.setattr(registry_mod, "_registry", router)
    pm = PermissionManager(policy={
        "calculator.evaluate": ToolPermission(level=PermissionLevel.AUTO),
    })
    result = Executor(permission_manager=pm).run(
        Step(tool="calculator.evaluate", args={})
    )
    assert result.success is False
    assert "expression" in result.error


def test_weather_network_failure_becomes_executor_failure(monkeypatch):
    from tools.weather import Weather
    router = ToolRouter()
    router.register(Weather())
    monkeypatch.setattr(registry_mod, "_registry", router)
    monkeypatch.setattr("tools.weather.urllib.request.urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    pm = PermissionManager(policy={"weather": ToolPermission(level=PermissionLevel.AUTO)})
    result = Executor(permission_manager=pm).run(
        Step(tool="weather", args={"city": "上海"})
    )
    assert result.success is False
    assert "offline" in result.error


def test_powershell_nonzero_is_failure(monkeypatch):
    from types import SimpleNamespace
    from tools.powershell import PowerShell
    router = ToolRouter()
    router.register(PowerShell())
    monkeypatch.setattr(registry_mod, "_registry", router)
    monkeypatch.setattr(
        "tools.powershell.subprocess.run",
        lambda *a, **k: SimpleNamespace(returncode=7, stdout="", stderr="bad cmd"),
    )
    pm = PermissionManager(policy={"powershell": ToolPermission(level=PermissionLevel.AUTO)})
    result = Executor(permission_manager=pm).run(
        Step(tool="powershell", args={"command": "Write-Error nope"})
    )
    assert result.success is False
    assert "exit code 7" in result.error


def test_filesystem_invalid_path_is_failure(monkeypatch, tmp_path):
    from tools.filesystem import Filesystem
    router = ToolRouter()
    router.register(Filesystem())
    monkeypatch.setattr(registry_mod, "_registry", router)
    pm = PermissionManager(policy={"filesystem": ToolPermission(level=PermissionLevel.AUTO)})
    result = Executor(permission_manager=pm).run(
        Step(tool="filesystem", args={"action": "read_file", "path": str(tmp_path / "missing.txt")})
    )
    assert result.success is False
    assert "不存在" in result.error
