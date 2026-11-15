"""
tools/registry.py — 全局 Tool 注册表

所有 Tool 在此注册，供 Planner / Executor / Permission 统一引用。
"""
from tools import ToolRouter
from utils.logger import get_logger

logger = get_logger("tool_registry")

_registry: ToolRouter | None = None


def get_registry() -> ToolRouter:
    """获取全局 ToolRouter 单例（懒加载注册所有 Tool）"""
    global _registry
    if _registry is not None:
        return _registry

    from tools import (calculator, weather, browser, windows, clipboard,
                       filesystem, powershell, adb, reminder, notes, memory,
                       memory_recall, affairs_query, skills_list, skills_run)

    router = ToolRouter()
    for mod in [calculator, weather, browser, windows, clipboard,
                filesystem, powershell, adb, reminder, notes, memory,
                memory_recall, affairs_query, skills_list, skills_run]:
        t = getattr(mod, 'tool', None)
        if t:
            router.register(t)
            logger.debug(f"registered: {t.name}")

    _registry = router
    logger.info(f"tool registry ready: {len(router._tools)} tools")
    return _registry
