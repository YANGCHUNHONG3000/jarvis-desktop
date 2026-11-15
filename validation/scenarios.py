"""
scenarios.py — Soak 测试场景池（RC-2B）

职责：定义可复用的 prompt 场景集合，供 soak_runner 的 `--scenario` 消费。

架构：
  - 每个场景是一个 **Scenario 对象**（dataclass），不是裸 list。
    这样未来能为场景扩展字段（weight / seed / timeout / expected_latency /
    description）而**不改变 Runner 接口**——今天成本几乎为零，以后扩展成本极低。
  - Runner(消费者) 只调 `resolve(name)` 拿池子，不关心场景内部结构。

当前场景（按方法论"不要设计未来功能"，只做当下真实存在的能力）：
  SMALL_TALK : 闲聊 + 少量控制命令（RC-1 延续，验证 Controller/Brain/TTS 生命周期）
  MATH       : 纯算术（不依赖工具路由，验证确定性输出）
  MIXED      : SMALL_TALK + MATH 加权混合（更贴近真实混合负载）
  RANDOM     : 全池随机（压力/探索用）

不提供 TOOLS / MEMORY：Agent Tool / Memory 尚未接入 Runtime（M16-M20 未做），
冒烟跑它们只会产出无信息量的失败，违背"对照组变量单一"。

用法（Runner 侧）：
    from scenarios import resolve
    pool = resolve("small_talk")     # 或 resolve("mixed")
    nxt = random.choice(pool.prompts)
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, List

# ── 基础 prompt 池 ──

_SMALL_TALK_PROMPTS = [
    "你好", "今天天气怎么样", "给我讲个笑话", "现在几点",
    "介绍一下你自己", "讲个故事", "今天星期几", "你叫什么名字",
    "你会做什么", "你在哪", "吃了没",
    # 控制类（较少，避免主导，验证 Controller 状态切换）
    "请停下来", "继续", "不要说话",
]

_MATH_PROMPTS = [
    "7 加 5 等于多少", "12 减 8 等于几", "3 乘以 4 是多少",
    "100 除以 25 等于", "8 加 6 等于", "9 乘以 9 是多少",
    "15 减 7 等于", "50 除以 5 等于", "20 加 13 等于",
    "6 的平方是多少", "2 加 2 乘 2 等于", "100 减 37 等于",
]


@dataclass
class Scenario:
    """一种可复现的 soak 场景。

    name       : 场景名（唯一，用于 --scenario 定位）
    prompts    : prompt 池（注入时随机取；随机种子由 runner --seed 控制）
    weight     : 预留——混合场景中该子池的权重（未用，未来 MIXED 可精细化）
    timeout    : 预留——该场景单 turn 期望/兜底超时秒（未用）
    expected_latency_ms : 预留——该场景期望延迟（未用，仅供报告对比）
    description: 人类可读说明（进 report）
    """
    name: str
    prompts: List[str]
    weight: float = 1.0
    timeout: float = 0.0
    expected_latency_ms: float = 0.0
    description: str = ""


# ── 场景定义（当前 4 个，按需求演进新增）──

SCENARIOS: Dict[str, Scenario] = {
    "small_talk": Scenario(
        name="small_talk",
        prompts=_SMALL_TALK_PROMPTS,
        description="闲聊 + 控制命令：验证 Brain/TTS/Controller 生命周期",
    ),
    "math": Scenario(
        name="math",
        prompts=_MATH_PROMPTS,
        description="纯算术：不依赖工具路由，验证确定性输出",
    ),
    "mixed": Scenario(
        name="mixed",
        prompts=_SMALL_TALK_PROMPTS + _MATH_PROMPTS,
        weight=0.5,
        description="SMALL_TALK + MATH 混合负载（接近真实分布）",
    ),
    "random": Scenario(
        name="random",
        prompts=_SMALL_TALK_PROMPTS + _MATH_PROMPTS,
        description="全池随机：压力 / 探索用",
    ),
}


# ── 工厂 ──

def names() -> List[str]:
    """可用场景名列表（供 CLI --help / 校验）。"""
    return sorted(SCENARIOS.keys())


def resolve(name: str) -> Scenario:
    """按名字返回场景对象。未知名字抛 KeyError（让调用方显式失败）。"""
    if name not in SCENARIOS:
        raise KeyError(
            f"unknown scenario: {name!r} (available: {', '.join(names())})"
        )
    return SCENARIOS[name]


def weighted_pick(*scenarios: Scenario) -> str:
    """预留：按 weight 从多个场景加权随机挑一个 prompt（未来 MIXED 精细化用）。
    当前未使用——MIXED 直接合并池。此函数表明扩展点，避免未来为加权重改接口。
    """
    weights = [s.weight for s in scenarios]
    chosen = random.choices(scenarios, weights=weights, k=1)[0]
    return random.choice(chosen.prompts)


if __name__ == "__main__":
    # 冒烟自检
    import sys
    for n in names():
        s = resolve(n)
        assert s.prompts, f"scenario {n} has empty prompts"
        ok = all(isinstance(p, str) and p for p in s.prompts)
        print(f"  {n:12s} prompts={len(s.prompts)} ok={ok}")
    print("SMOKE OK")
