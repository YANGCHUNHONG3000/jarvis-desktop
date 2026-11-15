"""
brain/plan.py — § Plan (data object, v0)

今天唯一的新概念/新变量：**Plan 作为一个数据对象是否值得存在。**

刻意最小化：
  - Plan      : goal + steps
  - PlanStep  : name + payload
  - 无 priority / score / cost / metadata / rollback / dependencies / children / graph
  - 这些以后让真实使用决定要不要长出来，不在今天发明。

命名说明（作者 19:51）：
  故意不叫 Step，避免与既有的 brain.planner.Step 冲突——避免出现两个 "Step" 类型，
  减少 reviewer 认知成本。这里叫 PlanStep。

兼容性：
  这是新 API 的入口。旧 Planner/Step/StepStatus 原样保留为 compatibility layer，
  今天不删除、不改 executor/scheduler/任何 import/调用链。
  真正的删除发生在「新 API 已证明值得存在以后」，不是今天。
"""
from dataclasses import dataclass, field
from typing import Any


@dataclass
class PlanStep:
    """计划中的单个执行动作（v0：只含最基本的 name/payload）。"""
    name: str
    payload: Any = None


@dataclass
class Plan:
    """一个可执行的计划（v0：goal + 有序 steps）。"""
    goal: str
    steps: list[PlanStep] = field(default_factory=list)
