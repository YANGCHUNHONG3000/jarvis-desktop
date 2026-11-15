"""Offline checks for Office scope labels and selector input bounds."""
import pytest
from types import SimpleNamespace

from agent_service import office_scope_panel as panel


def test_shift_range_returns_visible_inclusive_rows_and_handles_missing_anchor():
    visible = ["file", "group", "entry1", "entry2"]
    assert panel._range_nodes(visible, "group", "entry2") == ("group", "entry1", "entry2")
    assert panel._range_nodes(visible, "entry2", "group") == ("group", "entry1", "entry2")
    assert panel._range_nodes(visible, "collapsed", "entry2") == ("entry2",)


def test_set_visible_range_selects_rows_and_focuses_target():
    class Tree:
        selected = ()
        focused = None
        def selection_set(self, *nodes):
            self.selected = nodes
        def focus(self, node):
            self.focused = node

    tree = Tree()
    panel._set_visible_range(tree, ["file", "group", "entry"], "file", "entry")
    assert tree.selected == ("file", "group", "entry")
    assert tree.focused == "entry"


def test_shift_bindings_keep_anchor_on_ctrl_click_and_select_range():
    class Tree:
        def __init__(self):
            self.bindings, self.selected, self.current = {}, (), "group"
            self.children = {"": ["file"], "file": ["group", "other"],
                             "group": ["entry"], "other": []}
        def bind(self, sequence, callback, add=None):
            self.bindings[sequence] = callback
        def identify_row(self, y):
            return y
        def get_children(self, node):
            return self.children[node]
        def item(self, node, option):
            return option == "open" and node in ("file", "group")
        def focus(self, node=None):
            if node is not None:
                self.current = node
            return self.current
        def selection(self):
            return self.selected
        def selection_set(self, *nodes):
            self.selected = nodes

    class Event:
        def __init__(self, state, y):
            self.state, self.y = state, y

    tree = Tree()
    anchor = panel._bind_shift_range(tree)
    tree.bindings["<Button-1>"](Event(0, "group"))
    tree.bindings["<Button-1>"](Event(0x0004, "other"))
    assert anchor["item"] == "group"
    tree.bindings["<Shift-End>"](None)
    assert tree.selected == ("group", "entry", "other")
    assert tree.current == "other"


class KeyboardTree:
    def __init__(self):
        self.bindings, self.selected, self.current, self.seen = {}, ("word-row",), "word-row", []
        self.children = {"": ["word-row", "collapsed", "excel-row"], "collapsed": ["hidden-row"]}
    def bind(self, sequence, callback, add=None): self.bindings[sequence] = callback
    def get_children(self, node): return self.children.get(node, [])
    def item(self, node, option): return False
    def focus(self, node=None):
        if node is not None: self.current = node
        return self.current
    def see(self, node): self.seen.append(node)
    def selection(self): return self.selected
    def selection_set(self, *nodes): self.selected = nodes
    def selection_add(self, node): self.selected += (node,)
    def selection_remove(self, node): self.selected = tuple(n for n in self.selected if n != node)


def test_ctrl_navigation_preserves_selection_and_skips_collapsed_children():
    tree = KeyboardTree()
    panel._bind_shift_range(tree)
    for key, target in [("Down", "collapsed"), ("Down", "excel-row"), ("Down", "excel-row"),
                        ("Home", "word-row"), ("Up", "word-row"), ("End", "excel-row")]:
        assert tree.bindings[f"<Control-{key}>"](None) == "break"
        assert tree.current == target and tree.seen[-1] == target
        assert tree.selected == ("word-row",)
    assert "hidden-row" not in tree.seen


def test_ctrl_space_toggles_disjoint_focus_without_losing_existing_selection():
    tree = KeyboardTree()
    anchor = panel._bind_shift_range(tree)
    tree.bindings["<Control-End>"](None)
    assert tree.bindings["<Control-space>"](None) == "break"
    assert tree.selected == ("word-row", "excel-row") and anchor["item"] == "excel-row"
    tree.bindings["<Control-space>"](None)
    assert tree.selected == ("word-row",) and tree.current == "excel-row"
    tree.bindings["<Shift-Up>"](None)
    assert tree.selected == ("collapsed", "excel-row")


def test_ctrl_keyboard_shortcuts_do_nothing_for_empty_or_unfocused_tree():
    tree = KeyboardTree()
    panel._bind_shift_range(tree)
    tree.current = ""
    assert tree.bindings["<Control-space>"](None) == "break"
    assert tree.selected == ("word-row",)
    tree.children = {}
    assert tree.bindings["<Control-Down>"](None) == "break"
    assert tree.selected == ("word-row",) and not tree.seen


def test_word_scope_labels_use_zero_based_indices_as_one_based_display():
    cell = {"at": {"table_index": 0, "row_index": 1, "column_index": 2, "paragraph_index": 0},
            "value": "complete cell value", "editable": True}
    paragraph = {"at": {"paragraph_index": 0}, "value": "body text", "editable": False}

    assert panel._group(cell, "document") == "表格 1"
    assert panel._label(cell, "document") == "表行2列3 第1段"
    assert panel._group(paragraph, "document") == "Word 正文"
    assert panel._label(paragraph, "document") == "第1段  [只读]"


def test_spreadsheet_labels_use_contract_fields():
    entry = {"at": {"sheet": "Budget", "cell": "C4"}, "value": "42", "editable": True}
    assert panel._group(entry, "spreadsheet") == "工作表 Budget"
    assert panel._label(entry, "spreadsheet") == "C4"


def test_detail_text_preserves_full_path_and_long_value():
    path = "C:/reports/" + "long-name" * 20 + ".docx"
    value = "important value " * 200
    detail = panel._detail_text(path, {"value": value}, "第1段")
    assert path in detail and value in detail and "第1段" in detail


@pytest.mark.parametrize("records", [[], [{}] * 33])
def test_file_selector_rejects_empty_or_over_limit_without_opening(monkeypatch, records):
    monkeypatch.setattr(panel, "_modal", lambda *args: pytest.fail("window must not open"))
    with pytest.raises(ValueError):
        panel.open_file_selector(object(), records, lambda _selected: None)


def test_checked_leaf_set_deduplicates_parents_and_keeps_child_exclusion():
    checks = panel._ScopeChecks({'file': {(0, 0), (0, 1)}, 'group': {(0, 0), (0, 1)},
                                 'child': {(0, 0)}, 'other': {(1, 0)}})
    assert not checks.selected and checks.state('file') == '[ ]'
    checks.mark(['file', 'group', 'child'], True)
    assert checks.selected == {(0, 0), (0, 1)}
    checks.toggle('child')
    assert checks.selected == {(0, 1)} and checks.state('file') == checks.state('group') == '[-]'
    checks.toggle('other')
    assert checks.selected == {(0, 1), (1, 0)}
    checks.toggle('group')  # A partially checked group explicitly selects its missing leaf.
    assert checks.selected == {(0, 0), (0, 1), (1, 0)}
    checks.toggle('file')
    assert checks.selected == {(1, 0)}


@pytest.mark.parametrize('parent,screen', [((-600, -500, 780, 840), (1920, 1080)),
                                         ((1800, 950, 780, 840), (1920, 1080)),
                                         ((0, 0, 780, 840), (640, 480))])
def test_modal_position_keeps_client_and_frame_inside_tk_screen(parent, screen):
    geometry = panel._modal_geometry('850x560', parent, screen)
    size, left, top = geometry.split('+'); width, height = map(int, size.split('x'))
    assert 0 <= int(left) and int(left)+width+16 <= screen[0]
    assert 0 <= int(top) and int(top)+height+48 <= screen[1]


@pytest.fixture
def checkbox_ui(monkeypatch, tmp_path):
    buttons, labels, trees = {}, [], []
    class Widget:
        def __init__(self, *args, **kwargs):
            self.options, self.alive, self.text = kwargs, True, ''
        def pack(self, **kwargs): pass
        def grid(self, **kwargs): pass
        def grid_rowconfigure(self, *args, **kwargs): pass
        def grid_columnconfigure(self, *args, **kwargs): pass
        def configure(self, **kwargs): self.options.update(kwargs)
        def yview(self, *args): pass
        def xview(self, *args): pass
        def set(self, *args): pass
        def delete(self, *args): self.text = ''
        def insert(self, *args): self.text = args[-1]
        def destroy(self): self.alive = False
    class Tree(Widget):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.rows, self.bindings, self.selected, self.current, self.focus_calls = {}, {}, (), '', 0
            trees.append(self)
        def heading(self, *args, **kwargs): pass
        def column(self, *args, **kwargs): pass
        def insert(self, parent, where, iid, **kwargs): self.rows[iid] = {'parent': parent, 'open': False, **kwargs}
        def item(self, node, option=None, **kwargs):
            self.rows[node].update(kwargs)
            return self.rows[node].get(option) if option else self.rows[node]
        def get_children(self, node): return [key for key, row in self.rows.items() if row['parent'] == node]
        def bind(self, key, callback, add=None): self.bindings.setdefault(key, []).append(callback)
        def selection(self): return self.selected
        def selection_set(self, *nodes): self.selected = nodes
        def selection_add(self, node): self.selected = (*self.selected, node)
        def selection_remove(self, node): self.selected = tuple(n for n in self.selected if n != node)
        def focus(self, node=None):
            if node is not None: self.current = node
            return self.current
        def focus_set(self): self.focus_calls += 1
        def see(self, node): pass
        def identify_row(self, y): return y if y in self.rows else ''
        def identify_region(self, x, y):
            return 'heading' if y == 'heading' else 'nothing' if not y else 'tree' if x == 0 else 'cell'
        def identify_column(self, x): return f'#{x}'
        def set(self, node, column, value=None):
            index = {'include': 0, 'detail': 1}[column]
            values = list(self.rows[node]['values'])
            if value is not None: values[index] = value; self.rows[node]['values'] = tuple(values)
            return values[index]
        def fire(self, sequence, x=0, y='', state=0):
            event = SimpleNamespace(x=x, y=y, state=state)
            for callback in self.bindings.get(sequence, []):
                if callback(event) == 'break': return 'break'
    def label(*args, **kwargs):
        result = Widget(*args, **kwargs); labels.append(result); return result
    def button(*args, **kwargs):
        result = Widget(*args, **kwargs); buttons[kwargs['text']] = kwargs['command']; return result
    win = Widget()
    monkeypatch.setattr(panel, '_modal', lambda *args: (win, win.destroy))
    for name in ('Frame', 'Scrollbar'): monkeypatch.setattr(panel.ttk, name, Widget)
    monkeypatch.setattr(panel.ttk, 'Label', label)
    monkeypatch.setattr(panel.ttk, 'Button', button)
    monkeypatch.setattr(panel.ttk, 'Treeview', Tree)
    monkeypatch.setattr(panel.tk, 'Text', Widget)
    catalog = {'artifact_refs': None, 'files': [
        {'path': str(tmp_path/'word.docx'), 'sha256': 'a'*64, 'kind': 'document', 'entries': [
            {'at': {'paragraph_index': 0}, 'value': 'read only', 'editable': False},
            {'at': {'paragraph_index': 1}, 'value': 'editable', 'editable': True},
            {'at': {'table_index': 0, 'row_index': 0, 'column_index': 0, 'paragraph_index': 0}, 'value': 'table', 'editable': True}]},
        {'path': str(tmp_path/'sheet.xlsx'), 'sha256': 'b'*64, 'kind': 'spreadsheet', 'entries': [
            {'at': {'sheet': '预算', 'cell': 'A1'}, 'value': '项目', 'editable': True},
            {'at': {'sheet': '预算', 'cell': 'B4'}, 'value': {'formula': '=SUM(B2:B3)'}, 'editable': False},
            {'at': {'sheet': '预算', 'cell': 'A3'}, 'value': '纸张', 'editable': True},
            {'at': {'sheet': '保留页', 'cell': 'A1'}, 'value': 'unselected', 'editable': True}]}]}
    accepted = []
    panel.open_scope_selector(object(), catalog, accepted.append)
    return SimpleNamespace(tree=trees[0], win=win, buttons=buttons, labels=labels, accepted=accepted, catalog=catalog,
        count=lambda: next(w.options['text'] for w in labels if w.options.get('text', '').startswith('已勾选')))


def test_default_empty_and_blue_highlights_do_not_authorize_or_submit(checkbox_ui):
    ui = checkbox_ui
    assert '0 个位置 / 0 份文件' in ui.count()
    ui.tree.selection_set('f0', 'f1'); ui.tree.fire('<<TreeviewSelect>>')
    ui.buttons['使用勾选范围']()
    assert not ui.accepted and ui.win.alive and ui.tree.set('f0', 'include') == '[ ]'
    ui.buttons['取消']()
    assert not ui.win.alive and not ui.accepted


def test_only_authorization_column_clicks_toggle_once_and_plain_space_is_explicit(checkbox_ui):
    ui = checkbox_ui
    for x, y in [(0, 'f0'), (2, 'e0_1'), (1, 'heading'), (1, '')]:
        ui.tree.fire('<Button-1>', x, y); ui.tree.fire('<ButtonRelease-1>', x, y)
    assert '0 个位置' in ui.count()
    assert ui.tree.fire('<Button-1>', 1, 'e0_1') == 'break'
    assert '1 个位置 / 1 份文件' in ui.count() and ui.tree.focus_calls == 1
    ui.tree.fire('<Control-space>', state=0x0004)
    assert '1 个位置' in ui.count()  # Ctrl+space affects blue highlight only.
    ui.tree.fire('<space>', state=0x0001)
    assert '1 个位置' in ui.count()
    ui.tree.fire('<space>')
    assert '0 个位置' in ui.count()


def test_group_and_noncontiguous_entry_checks_submit_only_the_leaf_contract(checkbox_ui):
    ui = checkbox_ui
    ui.tree.fire('<Button-1>', 1, 'e0_1')
    ui.tree.fire('<Button-1>', 1, 'g1_0')
    assert '4 个位置 / 2 份文件（只读 1 项）' in ui.count()
    assert ui.tree.set('f0', 'include') == ui.tree.set('f1', 'include') == '[-]'
    assert ui.tree.set('g1_0', 'include') == '[x]'
    ui.buttons['使用勾选范围']()
    from agent_service.office_scope import selection_from_indices
    assert ui.accepted == [selection_from_indices(ui.catalog, [(0, 1), (1, 0), (1, 1), (1, 2)])]
    assert not ui.win.alive


def test_batch_parent_child_dedup_and_child_uncheck_survives_accept(checkbox_ui):
    ui = checkbox_ui
    ui.tree.selection_set('f0', 'g0_0', 'e0_0'); ui.buttons['勾选高亮项']()
    assert '3 个位置 / 1 份文件' in ui.count()
    ui.tree.selection_set('e0_1'); ui.buttons['取消高亮项']()
    assert ui.tree.set('f0', 'include') == ui.tree.set('g0_0', 'include') == '[-]'
    ui.buttons['使用勾选范围']()
    assert {'paragraph_index': 1} not in ui.accepted[0]['scope'][0]['locations']
    assert len(ui.accepted[0]['scope'][0]['locations']) == 2


def test_clear_all_and_readonly_only_remain_non_dispatching(checkbox_ui):
    ui = checkbox_ui
    ui.tree.fire('<Button-1>', 1, 'e1_1')
    assert '[只读]' in ui.tree.item('e1_1', 'text') and '只读 1 项' in ui.count()
    ui.buttons['使用勾选范围']()
    assert not ui.accepted and ui.win.alive
    ui.tree.selection_set('f0'); ui.buttons['勾选高亮项']()
    ui.buttons['全不选']()
    assert '0 个位置 / 0 份文件' in ui.count() and ui.tree.selection() == ('f0',)
    ui.buttons['使用勾选范围']()
    assert not ui.accepted and ui.win.alive
