"""Offline checks for the documentation-only generator."""

from tools.generate_runtime_index import INDEX, SOURCE, headings, main, render_index


def test_atx_levels_and_closing_hashes():
    text = "# Title\n\n ## 1. Chapter ##\n### Subsection\n####### not a heading\n#no-space\n    # indented code\n"
    assert list(headings(text)) == [(1, 1, "Title"), (3, 2, "1. Chapter"), (4, 3, "Subsection")]


def test_fences_ignore_fake_headings_and_wrong_closers():
    text = "# Real\n````python\n# fake\n```\n# still fake\n````\n~~~text\n## fake\n~~~\n## Real two\n"
    assert list(headings(text)) == [(1, 1, "Real"), (10, 2, "Real two")]


def test_normalized_lines_determinism_and_table_escaping():
    text = "# A | B\n\n## Child\n"
    assert render_index(text) == render_index(text.replace("\n", "\r\n"))
    assert "| 1 | 1 | A &#124; B |" in render_index(text)
    assert "| 3 | 2 | Child |" in render_index(text)


def test_check_never_writes_and_detects_body_edits(tmp_path):
    (tmp_path / "docs").mkdir()
    source, index = tmp_path / SOURCE, tmp_path / INDEX
    source.write_text("# Design\nbody\n", encoding="utf-8")
    assert main(["--check"], root=tmp_path) == 1
    assert not index.exists()
    assert main([], root=tmp_path) == 0
    original = index.read_bytes()
    stamp = index.stat().st_mtime_ns
    assert main([], root=tmp_path) == 0
    assert index.stat().st_mtime_ns == stamp
    assert main(["--check"], root=tmp_path) == 0
    source.write_text("# Design\nchanged\n", encoding="utf-8")
    assert main(["--check"], root=tmp_path) == 1
    assert index.read_bytes() == original
    assert main([], root=tmp_path) == 0
    assert main(["--check"], root=tmp_path) == 0
