"""Generate the Runtime design navigation index without reading application code."""

import argparse
import hashlib
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path("RUNTIME_DESIGN.md")
INDEX = Path("docs/RUNTIME_DESIGN_INDEX.md")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?)|[ \t]*)$")


def headings(text):
    """Yield (one-based line, level, title) for ATX headings outside code fences."""
    fence_char, fence_length = None, 0
    for line_number, line in enumerate(text.splitlines(), 1):
        fence = FENCE.match(line)
        if fence_char:
            if (fence and fence[1][0] == fence_char
                    and len(fence[1]) >= fence_length and not fence[2].strip()):
                fence_char = None
            continue
        if fence and not (fence[1][0] == "`" and "`" in fence[2]):
            fence_char, fence_length = fence[1][0], len(fence[1])
            continue
        heading = HEADING.match(line)
        if heading:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[2] or "").strip()
            yield line_number, len(heading[1]), title


def render_index(text):
    # Stable across Git's LF/CRLF checkouts; line numbers are identical in both.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    entries = list(headings(text))
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rows = [
        "# RUNTIME_DESIGN 自动生成行号目录", "",
        "来源：[RUNTIME_DESIGN.md](../RUNTIME_DESIGN.md)。"
        "行号从 1 开始，收录代码围栏之外的全部 ATX 标题。", "",
        "在仓库根目录运行 `python tools/generate_runtime_index.py` 更新；"
        "运行 `python tools/generate_runtime_index.py --check` 检查过期。"
        "修改设计后先更新本文件，再按行读取所需章节；勿手改目录。", "",
        f"来源 SHA-256（UTF-8，换行统一为 LF）：`{sha}`。共 {len(entries)} 个标题。", "",
        "| 行号 | 层级 | 标题 |", "|---:|---:|---|",
    ]
    for line, level, title in entries:
        title = title.replace("|", "&#124;")
        rows.append(f"| {line} | {level} | {title} |")
    return "\n".join(rows) + "\n"


def main(argv=None, *, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if index is stale; do not write")
    args = parser.parse_args(argv)
    target = root / INDEX
    expected = render_index((root / SOURCE).read_text(encoding="utf-8"))
    current = target.read_text(encoding="utf-8") if target.exists() else None
    if current == expected:
        print(f"OK: {INDEX.as_posix()}")
        return 0
    if args.check:
        print(f"STALE: run python tools/generate_runtime_index.py to update {INDEX.as_posix()}")
        return 1
    target.write_text(expected, encoding="utf-8", newline="\n")
    print(f"Updated: {INDEX.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
