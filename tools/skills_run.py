"""Tool adapter that invokes a reusable Skill workflow."""
from skills.runner import SkillRunner


class SkillsRun:
    name = "skills.run"
    description = (
        "运行已安装技能。skill_name=personal_affairs 时，必须同时提供 text 和 when，"
        "会在一次确认后依次保存笔记、长期记忆并设置提醒。"
    )

    def execute(self, **kwargs) -> str:
        # Flat arguments are the Planner-facing contract. Keep accepting a nested
        # input object for callers that adopted the Story-003 draft interface.
        inputs = kwargs.get("input")
        if not isinstance(inputs, dict):
            inputs = {
                key: value for key, value in kwargs.items()
                if key not in {"skill_name", "source_task_id"}
            }
        return SkillRunner().run(
            skill_name=kwargs.get("skill_name", ""),
            inputs=inputs,
            source_task_id=kwargs.get("source_task_id", ""),
        )


tool = SkillsRun()
