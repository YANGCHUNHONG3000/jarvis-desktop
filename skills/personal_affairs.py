"""Personal affairs Skill: save, remember, and schedule one commitment."""
from skills import SkillExecutionError, SkillStep


class PersonalAffairsSkill:
    name = "personal_affairs"
    description = (
        "个人事务管家：把同一件事逐字保存为本地笔记和长期记忆，并按明确时间设置提醒。"
        "输入字段：text（事项内容）、when（如‘明天下午3点’或‘in 5 minutes’）。"
    )

    def build_steps(self, inputs: dict) -> list[SkillStep]:
        text = inputs.get("text", "")
        when = inputs.get("when", "")
        if not isinstance(text, str) or not text.strip():
            raise SkillExecutionError("个人事务管家缺少非空 text，未执行任何操作。")
        if not isinstance(when, str) or not when.strip():
            raise SkillExecutionError("个人事务管家缺少明确 when，未执行任何操作。")

        # Prepare-before-write: time parsing must succeed before Notes is touched.
        from utils.time_parser import parse_due, TimeParseError
        try:
            due_at = parse_due(when)
        except TimeParseError as exc:
            raise SkillExecutionError(
                f"无法确定提醒时间，未保存笔记也未创建提醒（{exc.code}）：{when!r}。"
            ) from exc

        return [
            SkillStep("notes.add_note", {"text": text}),
            SkillStep("memory.remember", {"text": text}),
            SkillStep("reminder", {"text": text, "when": when, "due_at": due_at}),
        ]


skill = PersonalAffairsSkill()
