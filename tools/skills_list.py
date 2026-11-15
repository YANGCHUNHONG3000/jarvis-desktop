"""Read-only Tool adapter for listing reusable Skills."""
from skills.registry import get_skill_registry


class SkillsList:
    name = "skills.list"
    description = "列出 Jarvis 当前已经安装、可以调用的稳定技能工作流。无需参数。"

    def execute(self, **kwargs) -> str:
        items = get_skill_registry().list_skills()
        if not items:
            return "当前没有已安装技能。"
        return "\n".join(f"- {item['name']}: {item['description']}" for item in items)


tool = SkillsList()
