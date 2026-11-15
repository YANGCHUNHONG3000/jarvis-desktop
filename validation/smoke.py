"""validation/smoke.py — RFC-010 (ARCH-009) Smoke 组合器。

Smoke owns composition, not production defaults（RFC-010 §4.3）。

本文件是 Smoke 的组合所在地：用确定性 Provider 组出 0 secrets / 0 network /
0 hardware（0/0/0）的一次编排运行，验证平台 orchestration（不是产品能力）。

- 不解析任何参数（无 argparse / env / yaml）。全部硬编码，保证可重复
  （RFC-010 §6.2：Smoke 就应该可重复；以后 Nightly 再随机）。
- 不引入 provider selection source（那是 ARCH-010）。组合发生在 Python 调用层。
- 复用 soak_runner.run_soak() 的完整 Scenario → Lifecycle → Collector →
  Invariant → Artifacts 骨架（这正是 smoke 要验证的 orchestration）。

用法（CI / 本地）：
    python validation/smoke.py
"""
import os
import sys

# 保证以仓库根为 cwd 时能 import 到 llm/* 与 tts/* 与 validation/*
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from llm.deterministic import DeterministicProvider  # noqa: E402
from tts.deterministic import DeterministicTTSProvider  # noqa: E402
from validation.soak_runner import run_soak  # noqa: E402


def main() -> int:
    # 固定组合（确定性）—— Smoke owns composition
    return run_soak(
        scenario="small_talk",   # 固定
        turns=2,                 # 固定
        duration=25,             # 固定
        drain_timeout=20,        # 固定
        seed=13,                 # 固定
        no_player=True,          # CI 无声卡 → 不起真实 Player（headless）
        # 注入确定性 Provider（RFC-010 注入点；默认 None 会走 Selection → deepseek/volc）
        llm_provider=DeterministicProvider(),
        tts_provider=DeterministicTTSProvider(),
    )


if __name__ == "__main__":
    import sys
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 - 顶层兜底，非零退出供 CI 判定
        import traceback
        traceback.print_exc()
        sys.exit(2)
