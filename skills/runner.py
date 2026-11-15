"""Execute prepared Skill workflows through the existing Tool registry."""
from brain.permission import PermissionLevel, PermissionManager
from skills import SkillExecutionError
from skills.registry import get_skill_registry
from tools.registry import get_registry


class SkillRunner:
    """Runs a Skill after the outer ``skills.run`` confirmation was granted."""

    def __init__(self, skill_registry=None, tool_registry=None, permission=None):
        self._skills = skill_registry or get_skill_registry()
        self._tools = tool_registry or get_registry()
        self._permission = permission or PermissionManager()

    def run(self, skill_name: str, inputs: dict, source_task_id: str = "") -> str:
        skill = self._skills.get(skill_name)
        if skill is None:
            raise SkillExecutionError(f"未知技能：{skill_name}")
        if not isinstance(inputs, dict):
            raise SkillExecutionError("技能 input 必须是对象，未执行任何操作。")

        # build_steps validates the complete workflow before the first write.
        steps = skill.build_steps(inputs)
        if not steps:
            raise SkillExecutionError(f"技能 {skill_name} 没有可执行步骤。")

        for step in steps:
            if step.tool.startswith("skills."):
                raise SkillExecutionError("技能不允许递归调用另一个技能。")
            level = self._permission.check(step.tool, step.args)
            if level == PermissionLevel.BLOCK:
                raise SkillExecutionError(f"技能步骤被安全策略禁止：{step.tool}")

        results = []
        for index, step in enumerate(steps):
            args = dict(step.args)
            if source_task_id and step.tool in {"notes.add_note", "memory.remember", "reminder"}:
                args["source_task_id"] = f"{source_task_id}:{index}:{step.tool}"
            results.append(self._tools.call(step.tool, **args))
        return f"技能 {skill_name} 已完成：" + "；".join(results)
