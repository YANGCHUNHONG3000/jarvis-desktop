"""Global registry for reusable Jarvis Skills."""
from skills import Skill


class SkillRegistry:
    def __init__(self):
        self._skills: dict[str, Skill] = {}

    def register(self, skill: Skill) -> None:
        if not skill.name or skill.name in self._skills:
            raise ValueError(f"duplicate or empty skill name: {skill.name!r}")
        self._skills[skill.name] = skill

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def list_skills(self) -> list[dict[str, str]]:
        return [
            {"name": item.name, "description": item.description}
            for item in self._skills.values()
        ]


_registry: SkillRegistry | None = None


def get_skill_registry() -> SkillRegistry:
    global _registry
    if _registry is None:
        from skills.personal_affairs import skill
        registry = SkillRegistry()
        registry.register(skill)
        _registry = registry
    return _registry
