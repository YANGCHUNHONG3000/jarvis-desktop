"""Small modal selectors for choosing Office files and editable locations."""
from copy import deepcopy
from pathlib import Path
import tkinter as tk
from tkinter import ttk


def _modal_geometry(size, parent, screen):
    width, height = map(int, size.split('x'))
    screen_width, screen_height = screen
    # Reserve space for the window frame and taskbar on this Tk screen.
    width, height = min(width, max(1, screen_width - 32)), min(height, max(1, screen_height - 80))
    left, top, parent_width, parent_height = parent
    x, y = left + (parent_width-width)//2, top + (parent_height-height)//2
    x = max(0, min(max(16, x), max(0, screen_width-width-16)))
    y = max(0, min(max(16, y), max(0, screen_height-height-48)))
    return f'{width}x{height}+{x}+{y}'


def _modal(root, title, size):
    win = tk.Toplevel(root)
    win.title(title)
    win.transient(root)
    win.geometry(_modal_geometry(size,
        (root.winfo_rootx(), root.winfo_rooty(), root.winfo_width(), root.winfo_height()),
        (root.winfo_screenwidth(), root.winfo_screenheight())))
    win.grab_set()
    def close():
        try:
            win.grab_release()
        except tk.TclError:
            pass
        win.destroy()
    win.protocol("WM_DELETE_WINDOW", close)
    return win, close


def _range_nodes(visible_nodes, anchor, target):
    """Return the inclusive visible-row range between two tree item IDs."""
    try:
        start, end = visible_nodes.index(anchor), visible_nodes.index(target)
    except ValueError:
        return (target,)
    lo, hi = sorted((start, end))
    return tuple(visible_nodes[lo:hi + 1])


def _set_visible_range(tree, visible_nodes, anchor, target):
    nodes = _range_nodes(visible_nodes, anchor, target)
    tree.selection_set(*nodes)
    tree.focus(target)


def _visible_tree_nodes(tree):
    result = []
    def visit(parent):
        for node in tree.get_children(parent):
            result.append(node)
            if tree.item(node, "open"):
                visit(node)
    visit("")
    return result


def _bind_shift_range(tree):
    anchor = {"item": None}
    def clicked(event):
        # Ctrl-click adds/removes a row; preserve the previous range anchor.
        if not (event.state & (0x0004 | 0x0001)):
            item = tree.identify_row(event.y)
            if item:
                anchor["item"] = item
    tree.bind("<Button-1>", clicked, add="+")

    def move(key, select_range):
        visible = _visible_tree_nodes(tree)
        if not visible:
            return "break"
        current = tree.focus() or (tree.selection()[-1] if tree.selection() else visible[0])
        try:
            position = visible.index(current)
        except ValueError:
            position = 0
        target_position = {"Up": max(0, position - 1), "Down": min(len(visible) - 1, position + 1),
                           "Home": 0, "End": len(visible) - 1}[key]
        target = visible[target_position]
        if select_range:
            if anchor["item"] not in visible:
                anchor["item"] = current if current in visible else target
            _set_visible_range(tree, visible, anchor["item"], target)
        else:
            tree.focus(target)
            tree.see(target)
        return "break"

    def toggle(event):
        current = tree.focus()
        if current in _visible_tree_nodes(tree):
            if current in tree.selection():
                tree.selection_remove(current)
            else:
                tree.selection_add(current)
            anchor["item"] = current
        return "break"

    for key in ("Up", "Down", "Home", "End"):
        tree.bind(f"<Shift-{key}>", lambda event, key=key: move(key, True), add="+")
        tree.bind(f"<Control-{key}>", lambda event, key=key: move(key, False), add="+")
    tree.bind("<Control-space>", toggle, add="+")
    return anchor


def open_file_selector(root, records, on_selected):
    records = deepcopy(list(records))
    if not records:
        raise ValueError("没有可接入的 Office 文件。")
    if len(records) > 32:
        raise ValueError("一次最多选择 32 个 Office 文件。")
    win, close = _modal(root, "选择 Office 文件", "760x440")
    ttk.Label(win, text="选择最多 4 个文件接入编辑。", anchor="w").pack(fill="x", padx=12, pady=(12, 6))
    files_area = ttk.Frame(win)
    files_area.pack(fill="both", expand=True, padx=12, pady=4)
    box = tk.Listbox(files_area, selectmode=tk.EXTENDED, exportselection=False)
    xscroll = ttk.Scrollbar(files_area, orient="horizontal", command=box.xview)
    box.configure(xscrollcommand=xscroll.set)
    box.pack(fill="both", expand=True)
    xscroll.pack(fill="x")
    for i, rec in enumerate(records, 1):
        path = str(rec.get("path", ""))
        kind = "Word" if Path(path).suffix.lower() in (".doc", ".docx", ".rtf") else "Excel"
        box.insert(tk.END, f"{i}. {kind}  {Path(path).name}  —  {path}")
    if len(records) <= 4:
        for i in range(len(records)):
            box.selection_set(i)
    status = ttk.Label(win, text="", anchor="w")
    status.pack(fill="x", padx=12, pady=4)
    def accept():
        indices = box.curselection()
        if not indices:
            status.configure(text="请至少选择一个文件。")
            return
        if len(indices) > 4:
            status.configure(text="最多选择 4 个文件。")
            return
        on_selected(deepcopy([records[i] for i in indices]))
        close()
    buttons = ttk.Frame(win)
    buttons.pack(fill="x", padx=12, pady=(4, 12))
    ttk.Button(buttons, text="接入选中文件", command=accept).pack(side="right")
    ttk.Button(buttons, text="取消", command=close).pack(side="right", padx=8)
    return win


def _group(entry, kind):
    at = entry.get("at", {})
    if kind == "spreadsheet":
        return f"工作表 {at['sheet']}"
    table = at.get("table_index")
    return f"表格 {int(table) + 1}" if table is not None else "Word 正文"


def _label(entry, kind):
    at, value = entry.get("at", {}), entry.get("value", "")
    if kind == "spreadsheet":
        loc = at["cell"]
    else:
        row, col = at.get("row_index"), at.get("column_index")
        loc = (f"表行{int(row)+1}列{int(col)+1} 第{at['paragraph_index']+1}段" if row is not None and col is not None
               else f"第{int(at['paragraph_index'])+1}段")
    return loc + ("  [只读]" if not entry.get("editable", False) else "")


def _detail_text(path, entry=None, heading=""):
    lines = [f"文件：{path}"]
    if heading:
        lines.append(heading)
    if entry is not None:
        lines.append("原值：" + str(entry.get("value", "")))
    return "\n".join(lines)


class _ScopeChecks:
    """Authorization is a leaf set, independent of Treeview's blue highlight."""
    def __init__(self, coverage):
        self.coverage = {node: frozenset(pairs) for node, pairs in coverage.items()}
        self.selected = set()

    def mark(self, nodes, included):
        pairs = set().union(*(self.coverage.get(node, ()) for node in nodes))
        if included: self.selected.update(pairs)
        else: self.selected.difference_update(pairs)

    def toggle(self, node):
        pairs = self.coverage.get(node, frozenset())
        self.mark([node], not pairs.issubset(self.selected))

    def state(self, node):
        pairs = self.coverage[node]
        if not pairs: return '--'
        if pairs.issubset(self.selected): return '[x]'
        return '[-]' if pairs & self.selected else '[ ]'


def open_scope_selector(root, catalog, on_selected):
    catalog = deepcopy(catalog)
    files = catalog.get("files", [])
    win, close = _modal(root, "选择编辑范围", "850x560")
    ttk.Label(win, text="只按勾选列授权：点 [ ] 或按空格可累加/取消；文件和分组覆盖其条目。只读项仅作上下文。", anchor="w").pack(fill="x", padx=12, pady=(12, 2))
    ttk.Label(win, text="蓝色高亮仅查看详情，Ctrl/Shift 只改变高亮；需要批选时再点“勾选高亮项”。", anchor="w").pack(fill="x", padx=12, pady=(0, 4))
    contents = ttk.Frame(win)
    contents.pack(fill='both',expand=True,padx=12,pady=4)
    tree = ttk.Treeview(contents, columns=("include", "detail"), show="tree headings", selectmode="extended", height=6)
    tree.heading("#0", text="文件 / 分组 / 条目")
    tree.heading("include", text="授权")
    tree.heading("detail", text="内容")
    tree.column("#0", width=310, stretch=True)
    tree.column("include", width=64, minwidth=64, stretch=False, anchor="center")
    tree.column("detail", width=400, stretch=True)
    scroll = ttk.Scrollbar(contents, orient="vertical", command=tree.yview)
    xscroll = ttk.Scrollbar(contents, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=scroll.set, xscrollcommand=xscroll.set)
    tree.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    xscroll.grid(row=1, column=0, sticky="ew")
    contents.grid_rowconfigure(0, weight=1)
    contents.grid_columnconfigure(0, weight=1)
    file_nodes = {}
    coverage = {}
    node_details = {}
    for fi, file in enumerate(files):
        path = str(file.get("path", ""))
        fnode = f"f{fi}"
        file_nodes[fnode] = fi
        coverage[fnode] = set()
        tree.insert("", "end", iid=fnode, text=Path(path).name or path, values=("[ ]", path))
        node_details[fnode] = _detail_text(path)
        groups = {}
        for ei, entry in enumerate(file.get("entries", [])):
            group = _group(entry, file.get("kind"))
            if group not in groups:
                gnode = f"g{fi}_{len(groups)}"
                groups[group] = gnode
                coverage[gnode] = set()
                tree.insert(fnode, "end", iid=gnode, text=group, values=("[ ]", ""))
                node_details[gnode] = _detail_text(path, heading=group)
            inode = f"e{fi}_{ei}"
            coverage[inode] = {(fi, ei)}
            coverage[fnode].add((fi, ei)); coverage[groups[group]].add((fi, ei))
            tree.insert(groups[group], "end", iid=inode, text=_label(entry, file.get("kind")),
                        values=("[ ]", " ".join(str(entry.get("value", "")).split())))
            node_details[inode] = _detail_text(path, entry, _label(entry, file.get("kind")))
        tree.item(fnode, open=True)
    checks = _ScopeChecks(coverage)
    _bind_shift_range(tree)
    detail_frame = ttk.Frame(win)
    detail_frame.pack(fill="x", padx=12, pady=(0, 4))
    ttk.Label(detail_frame, text="选中内容详情（完整路径与原值）", anchor="w").pack(fill="x")
    detail_body = ttk.Frame(detail_frame)
    detail_body.pack(fill="x")
    detail = tk.Text(detail_body, height=4, wrap="word", state="disabled")
    detail_scroll = ttk.Scrollbar(detail_body, orient="vertical", command=detail.yview)
    detail.configure(yscrollcommand=detail_scroll.set)
    detail.pack(side="left", fill="x", expand=True)
    detail_scroll.pack(side="right", fill="y")
    def show_detail(_event=None):
        node = tree.focus()
        text = node_details.get(node, "")
        detail.configure(state="normal")
        detail.delete("1.0", "end")
        detail.insert("1.0", text)
        detail.configure(state="disabled")
    tree.bind("<<TreeviewSelect>>", show_detail, add="+")
    tree.bind("<ButtonRelease-1>", show_detail, add="+")
    if file_nodes:
        tree.focus(next(iter(file_nodes)))
        show_detail()
    status = ttk.Label(win, text="", anchor="w")
    status.pack(fill="x", padx=12, pady=4)
    count = ttk.Label(win, text="", anchor="w")
    count.pack(fill="x", padx=12, pady=(0, 4))
    def refresh():
        for node in coverage: tree.set(node, "include", checks.state(node))
        positions = checks.selected
        readonly = sum(files[fi]['entries'][ei].get('editable') is not True for fi, ei in positions)
        count.configure(text=f"已勾选 {len(positions)} 个位置 / {len({fi for fi, _ in positions})} 份文件（只读 {readonly} 项）。仅勾选项进入下一步。")
        status.configure(text="")
    def toggle(node):
        if node not in coverage: return
        checks.toggle(node); tree.focus(node); show_detail(); refresh()
    def clicked(event):
        if tree.identify_region(event.x, event.y) == 'cell' and tree.identify_column(event.x) == '#1':
            node = tree.identify_row(event.y)
            if node in coverage:
                tree.focus_set()
                toggle(node)
                return 'break'
    def space(event):
        if not (event.state & (0x0004 | 0x0001)): toggle(tree.focus())
        return 'break'
    tree.bind('<Button-1>', clicked, add='+')
    tree.bind('<space>', space, add='+')
    def mark_highlight(included):
        nodes = tree.selection()
        if not nodes:
            status.configure(text="请先高亮需要批选的行，或直接单击授权列。")
            return
        checks.mark(nodes, included); refresh()
    def clear():
        checks.selected.clear(); refresh()
    options = ttk.Frame(win); options.pack(fill='x', padx=12, pady=(0, 4))
    ttk.Button(options, text="全不选", command=clear).pack(side='left')
    ttk.Button(options, text="勾选高亮项", command=lambda: mark_highlight(True)).pack(side='left', padx=6)
    ttk.Button(options, text="取消高亮项", command=lambda: mark_highlight(False)).pack(side='left')
    refresh()
    def accept():
        from .office_scope import selection_from_indices
        try:
            result = selection_from_indices(catalog, sorted(checks.selected))
        except ValueError as exc:
            status.configure(text=str(exc))
            return
        on_selected(result)
        close()
    buttons = ttk.Frame(win)
    buttons.pack(fill="x", padx=12, pady=(4, 12))
    ttk.Button(buttons, text="使用勾选范围", command=accept).pack(side="right")
    ttk.Button(buttons, text="取消", command=close).pack(side="right", padx=8)
    return win
