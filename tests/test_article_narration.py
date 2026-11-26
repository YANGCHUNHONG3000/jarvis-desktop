import json

import pytest

from agent_service.article_narration import article_units, director_request, narration_sections
from agent_service.voice_expression import PERSONA, load_persona


BLOCKS = ["小标题", " “真的吗？！” 她笑了。", "", "最后一行含 3.5 和 Tak for sidst."]


def section(start, end, style="storytelling", **overrides):
    return dict({"start": start, "end": end, "style": style, "speech_rate": -9, "direction": "“笑”字带一点松快。"}, **overrides)


def test_source_units_preserve_layout_and_numbered_request_matches_them():
    units = article_units(BLOCKS)
    assert units == ["小标题\n ", "“真的吗？！” ", "她笑了。\n\n", "最后一行含 3.5 和 Tak for sidst."]
    assert "".join(units) == "\n".join(BLOCKS)
    request = director_request(BLOCKS)
    assert set(request) == {"instructions", "input", "text"}
    assert json.loads(request["input"]) == [{"id": i, "text": u} for i, u in enumerate(units, 1)]
    declared_styles = request["text"]["format"]["schema"]["properties"]["sections"]["items"]["properties"]["style"]
    assert declared_styles["enum"] == list(load_persona(PERSONA)[0]["styles"])


def test_sections_use_original_text_and_forward_actual_persona_directions():
    plan = {"overall_style": "同一个人讲一段旧事。", "sections": [section(1, 2), section(3, 4, "playful")]}
    parts = narration_sections(plan, BLOCKS)
    assert "".join(text for text, _ in parts) == "\n".join(BLOCKS)
    template = load_persona(PERSONA)[0]["styles"]
    for (_, control), entry in zip(parts, plan["sections"]):
        assert set(control) == {"speech_rate", "context_text"}
        assert control["speech_rate"] == entry["speech_rate"]
        for desired in (plan["overall_style"], template[entry["style"]], entry["direction"]):
            assert desired in control["context_text"]


@pytest.mark.parametrize("sections", [
    [section(True, 4)], [section(1, 5)], [section(1, 3)], [section(1, 2), section(4, 4)],
    [section(1, 2), section(2, 4)], [section(1, 2), section(3, 4, "made_up")],
    [section(1, 4, speech_rate=True)], [section(1, 4, speech_rate=101)],
    [section(1, 4, direction="  ")], [section(1, 4, text="改写原文")],
])
def test_bad_plan_fails_before_the_caller_receives_any_sections(sections):
    with pytest.raises(ValueError):
        narration_sections({"overall_style": "同一位读者。", "sections": sections}, BLOCKS)


@pytest.mark.parametrize("blocks", [[], [" \t", ""], "正文", [None]])
def test_bad_article_rejected(blocks):
    with pytest.raises(ValueError):
        article_units(blocks)
