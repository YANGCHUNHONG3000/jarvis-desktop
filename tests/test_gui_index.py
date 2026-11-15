"""Offline GUI navigation tests; the GUI itself is never imported or started."""
import ast
from pathlib import Path

import pytest

from tools.generate_gui_index import INDEX, SOURCE, analyze, main, render_index, symbols


SAMPLE = '''raise RuntimeError("AST only: do not execute")
def main():
    tabs = ttk.Notebook(root)
    first, second = ttk.Frame(tabs), ttk.Frame(tabs)
    tabs.add(first, text="任务")
    tabs.add(second, text="历史")
    row = ttk.Frame(first)
    button = ttk.Button(row, command=lambda: second.configure(text="deferred"))
    button.pack()
    def shared():
        ttk.Label(second, text="runtime only").pack()
        def work():
            return 1
        return work()
    ttk.Label(first, text="later block").pack()
    field = ttk.Entry(master=second)
    field.pack()
    from agent_service.extra_panel import attach as build
    external = build(tabs, root)
    external.on_artifacts = shared
    if unavailable:
        fallback = ttk.Frame(tabs)
        tabs.add(fallback, text="未启动")
'''


def test_panels_tuple_assignment_descendants_and_noncontiguous_ranges():
    panels = analyze(SAMPLE)["panels"]
    assert [(p["name"], p["title"]) for p in panels] == [
        ("first", "任务"), ("second", "历史"), ("fallback", "未启动")]
    assert panels[0]["create"] == [(4, 4)]
    assert panels[0]["mount"] == (5, 5)
    assert panels[0]["layout"] == [(7, 9), (15, 15)]
    # Deferred lambda/inner callback references do not become layout ownership.
    assert panels[1]["layout"] == [(16, 17)]
    assert panels[2]["create"] == [(22, 22)]
    assert panels[2]["mount"] == (23, 23)


def test_external_alias_mount_wiring_and_nested_symbols():
    data = analyze(SAMPLE)
    assert data["external"] == [{"module": "agent_service.extra_panel", "function": "attach",
                                 "call": (19, 19), "wiring": [(20, 20)]}]
    assert data["symbols"] == [("main", 2, 23), ("main.shared", 10, 14), ("main.shared.work", 12, 13)]


def test_decorators_async_methods_and_fake_def_in_string():
    text = '@decorate\nasync def run():\n    "def not_a_function():"\n    class State:\n        def read(self):\n            pass\n'
    assert symbols(ast.parse(text)) == [("run", 1, 6), ("run.State", 4, 6), ("run.State.read", 5, 6)]


def test_determinism_newlines_and_markdown_table_escaping():
    text = SAMPLE.replace('text="任务"', 'text="任务 | 来源"')
    rendered = render_index(text)
    assert rendered == render_index(text.replace("\n", "\r\n"))
    assert "任务 &#124; 来源" in rendered
    assert "../agent_service/extra_panel.py" in rendered


def test_check_missing_stale_body_changes_no_write_and_parse_failure(tmp_path):
    (tmp_path / "docs").mkdir()
    source, target = tmp_path / SOURCE, tmp_path / INDEX
    source.write_text(SAMPLE, encoding="utf-8")
    assert main(["--check"], root=tmp_path) == 1
    assert not target.exists()
    assert main([], root=tmp_path) == 0
    stamp, raw = target.stat().st_mtime_ns, target.read_bytes()
    assert main([], root=tmp_path) == 0
    assert target.stat().st_mtime_ns == stamp
    assert main(["--check"], root=tmp_path) == 0
    source.write_text(SAMPLE.replace("later block", "changed body"), encoding="utf-8")
    assert main(["--check"], root=tmp_path) == 1
    assert target.read_bytes() == raw
    assert main([], root=tmp_path) == 0
    raw = target.read_bytes()
    source.write_text("def invalid(:", encoding="utf-8")
    assert main([], root=tmp_path) == 2
    assert target.read_bytes() == raw


def test_unsupported_inline_registration_fails_explicitly():
    with pytest.raises(ValueError, match="Unsupported panel registration"):
        analyze(SAMPLE.replace('tabs.add(first, text="任务")', 'tabs.add(ttk.Frame(tabs), text="任务")'))


def test_real_gui_index_matches_all_ast_symbols_and_known_panel_anchors():
    root = Path(__file__).resolve().parents[1]
    source = (root / SOURCE).read_text(encoding="utf-8")
    data = analyze(source)
    nodes = [n for n in ast.walk(ast.parse(source)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    assert len(data["symbols"]) == len(nodes)
    expected_spans = {(min([n.lineno] + [d.lineno for d in n.decorator_list]), n.end_lineno) for n in nodes}
    assert {(start, end) for _, start, end in data["symbols"]} == expected_spans
    assert {p["name"] for p in data["panels"]} == {
        "task_tab", "note_tab", "research_tab", "history_tab", "capability_tab", "unavailable"}
    assert {e["function"] for e in data["external"]} == {"attach_computer_tab", "attach_goal_tab", "attach_mailbox_tab"}
    for panel in data["panels"]:
        start, end = panel["mount"]
        assert f"tabs.add({panel['name']}" in "\n".join(source.splitlines()[start-1:end])
    for entry in data["external"]:
        assert (root / (entry["module"].replace(".", "/") + ".py")).is_file()
    assert (root / INDEX).read_text(encoding="utf-8") == render_index(source)
