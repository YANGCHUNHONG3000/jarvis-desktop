"""Build a static GUI navigation index using AST only; never import the GUI."""

import argparse
import ast
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path("run_jarvis_assistant.py")
INDEX = Path("docs/GUI_INDEX.md")
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def local_nodes(node):
    """Walk executable syntax in this scope, excluding deferred scopes."""
    if isinstance(node, SCOPES):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from local_nodes(child)


def symbols(tree):
    result = []

    def visit(node, parents=()):
        if isinstance(node, SCOPES[:-1]):
            parents = (*parents, node.name)
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            result.append((".".join(parents), start, node.end_lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, parents)

    visit(tree)
    return sorted(result, key=lambda row: (row[1], row[2]))


def assignments(node):
    def pairs(target, value):
        if isinstance(target, ast.Name):
            yield target.id, value
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
            for left, right in zip(target.elts, value.elts):
                yield from pairs(left, right)

    if isinstance(node, ast.Assign):
        for target in node.targets:
            yield from pairs(target, node.value)
    elif isinstance(node, ast.AnnAssign):
        yield from pairs(node.target, node.value)


def tk_call(node, kind=None):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id in {"tk", "ttk"}
            and (kind is None or node.func.attr == kind))


def ranges(spans):
    result = []
    for start, end in sorted(set(spans)):
        if result and start <= result[-1][1] + 1:
            result[-1] = (result[-1][0], max(end, result[-1][1]))
        else:
            result.append((start, end))
    return result


def analyze(text):
    tree = ast.parse(text)
    main = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"), None)
    if main is None:
        raise ValueError("No top-level main() found")
    nodes = [n for statement in main.body for n in local_nodes(statement)]
    statements = sorted((n for n in nodes if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Expr))),
                        key=lambda n: n.lineno)
    notebook_names = {name for n in statements for name, value in assignments(n) if tk_call(value, "Notebook")}
    if not notebook_names:
        raise ValueError("No static tk/ttk Notebook assignment found")
    panels = []
    for node in nodes:
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id in notebook_names
                and node.func.attr == "add"):
            if not node.args or not isinstance(node.args[0], ast.Name):
                raise ValueError(f"Unsupported panel registration at line {node.lineno}; inspect source")
            label = next((k.value for k in node.keywords if k.arg == "text"), None)
            title = label.value if isinstance(label, ast.Constant) and isinstance(label.value, str) else "动态标题（查源码）"
            panels.append({"name": node.args[0].id, "title": title,
                           "mount": (node.lineno, node.end_lineno), "create": [], "layout": []})

    imports = {alias.asname or alias.name: (node.module, alias.name)
               for node in nodes if isinstance(node, ast.ImportFrom) and node.module
               for alias in node.names}
    external = []
    for node in nodes:
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in imports
                and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in notebook_names):
            module, name = imports[node.func.id]
            external.append({"module": module, "function": name,
                             "call": (node.lineno, node.end_lineno), "wiring": []})
    attached = {name: e for statement in statements for name, value in assignments(statement)
                for e in external if isinstance(value, ast.Call) and value.lineno == e["call"][0]}
    owners = {p["name"]: p["name"] for p in panels}
    by_name = {p["name"]: p for p in panels}
    for statement in statements:
        span = (statement.lineno, statement.end_lineno)
        created = set()
        for name, value in assignments(statement):
            if name in by_name:
                by_name[name]["create"].append(span)
                created.add(name)
            elif tk_call(value):
                parent = value.args[0] if value.args else next((k.value for k in value.keywords if k.arg == "master"), None)
                if isinstance(parent, ast.Name) and parent.id in owners:
                    owners[name] = owners[parent.id]
                else:
                    owners.pop(name, None)
            else:
                owners.pop(name, None)
        used = {n.id for n in local_nodes(statement) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        for owner in {owners[name] for name in used if name in owners} - created:
            panel = by_name[owner]
            if span != panel["mount"]:
                panel["layout"].append(span)
        for name in used & attached.keys():
            attached[name]["wiring"].append(span)
    for panel in panels:
        panel["create"], panel["layout"] = ranges(panel["create"]), ranges(panel["layout"])
    for entry in external:
        entry["wiring"] = ranges(entry["wiring"])
    return {"symbols": symbols(tree), "panels": panels, "external": external}


def span_text(spans):
    return "、".join(str(a) if a == b else f"{a}–{b}" for a, b in spans) or "—"


def cell(text):
    return str(text).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def render_index(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    data = analyze(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    rows = ["# 主 GUI 自动生成定位索引", "",
            "来源：[run_jarvis_assistant.py](../run_jarvis_assistant.py)。行号从 1 开始，范围含首尾。仅解析语法，不导入或运行 GUI。", "",
            "更新：`python tools/generate_gui_index.py`；只读过期检查：`python tools/generate_gui_index.py --check`。"
            "编辑源码后更新索引；勿手改。按需搜索本目录中的符号或面板，不列为启动必读。", "",
            f"来源 SHA-256（UTF-8，换行统一为 LF）：`{digest}`。", "",
            "定向读取示例：`rg -n 'start_task|历史任务' docs/GUI_INDEX.md`；找到范围后用 "
            "`Get-Content run_jarvis_assistant.py -Encoding UTF8 | Select-Object -Skip <起始行减1> -First <行数>`。"
            "大函数先查其嵌套函数及目标符号，再读必要上下文与依赖，避免直接输出整个 main/poll_once。", "",
            "## 内嵌面板定位", "",
            "区段来自 main 当前作用域中的面板注册、控件父节点及直接引用语句，可能不连续。"
            "布局栏包含绑定；独立状态变量、动态引用和运行期回调不保证归属，另查函数表。共享回调不强行归入单个面板。", "",
            "| 面板 / 变量 | 创建 | 注册 | 布局和直接引用 |", "|---|---|---|---|"]
    for p in data["panels"]:
        rows.append(f"| {cell(p['title'])} / `{p['name']}` | {span_text(p['create'])} | "
                    f"{span_text([p['mount']])} | {span_text(p['layout'])} |")
    rows += ["", "## 外部面板入口", "", "本表仅列主 GUI 中的挂载和接线位置；外部面板内部布局按入口文件查找。", "",
             "| 入口文件 / 函数 | 挂载调用 | 后续直接接线 |", "|---|---|---|"]
    for e in data["external"]:
        path = e["module"].replace(".", "/") + ".py"
        rows.append(f"| [{path}](../{path}) / `{e['function']}` | {span_text([e['call']])} | {span_text(e['wiring'])} |")
    rows += ["", f"## 函数与类（共 {len(data['symbols'])} 项）", "",
             "包含嵌套闭包、异步函数、类与方法；起始行包含装饰器。同名闭包以起止行区分，须查看全部匹配。匿名 lambda 随所属语句定位。", "",
             "| 限定名称 | 起止行 |", "|---|---|"]
    rows += [f"| `{name}` | {start}–{end} |" for name, start, end in data["symbols"]]
    return "\n".join(rows) + "\n"


def main(argv=None, *, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on stale index without writing")
    args = parser.parse_args(argv)
    target = root / INDEX
    try:
        expected = render_index((root / SOURCE).read_text(encoding="utf-8"))
    except (SyntaxError, ValueError) as exc:
        print(f"ERROR: {exc}")
        return 2
    current = target.read_text(encoding="utf-8") if target.exists() else None
    if current == expected:
        print(f"OK: {INDEX.as_posix()}")
        return 0
    if args.check:
        print("STALE: run python tools/generate_gui_index.py")
        return 1
    target.write_text(expected, encoding="utf-8", newline="\n")
    print(f"Updated: {INDEX.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
