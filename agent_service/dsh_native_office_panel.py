"""Local Office selection and existing per-diff review for the native DSH UI."""
from copy import deepcopy
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, ttk

from . import office_handoff, office_scope
from .computer import ComputerSession


def catalog_sources(base, files, *, source_run=None, source_kind='completed', stop=lambda: False):
    """Resolve managed provenance before cataloging; never fall back after failure."""
    refs = None
    expected = None
    if source_run is not None:
        from .dsh_native_tasks import _inspect_run
        if source_kind != 'completed':
            raise ValueError('native_office_partial_source_unsupported')
        checked = _inspect_run(source_run)
        managed = checked.get('office_sources')
        if managed:
            records, refs = deepcopy(managed['records']), deepcopy(managed['artifact_refs'])
            files = [r['path'] for r in records]
        else:
            records = [{'path': a['path'], 'sha256': a['sha256']} for a in checked['artifacts']
                       if Path(a['path']).suffix.lower() in {'.docx', '.xlsx'}]
            if not records:
                return {'office_source_absent': True}
            refs = office_handoff.select_outputs(records)
            files = [r['path'] for r in records]
        expected = {r['path']: r['sha256'] for r in records}
    else:
        from .artifact_source import require_external_source_file, ArtifactSourceError
        from .computer_goal_adapters import TASK_BASE
        from .office_edit import _hash
        external = []
        for path in files:
            try:
                require_external_source_file(path, TASK_BASE)
                external.append(True)
            except ArtifactSourceError as exc:
                if str(exc) != 'source_generated_requires_reference':
                    raise
                external.append(False)
        if external and not all(external):
            if any(external):
                raise ValueError('native_office_mixed_provenance_requires_separate_task')
            refs = office_handoff.select_outputs([
                {'path': str(Path(path).absolute()), 'sha256': _hash(Path(path))} for path in files])
    session = ComputerSession.create(Path(base) / 'office-previews')
    if refs is not None and any(ref is None for ref in refs):
        # OfficeSession keeps one provenance slot per current source, including
        # external originals alongside newly verified edit copies.
        if (not 1 <= len(files) <= office_scope.MAX_EDIT_FILES or len(refs) != len(files)
                or len({Path(path).resolve() for path in files}) != len(files)):
            raise ValueError('native_office_source_count_invalid')
        catalog = {'files': [], 'artifact_refs': deepcopy(refs)}
        for path, ref in zip(files, refs):
            part = office_scope.inspect_files(session, [path],
                artifact_refs=None if ref is None else [ref], stop=stop)
            catalog['files'].extend(part['files'])
        if sum(len(file['entries']) for file in catalog['files']) > 2000:
            raise ValueError('office_scope_catalog_too_large')
    else:
        catalog = office_scope.inspect_files(session, files, artifact_refs=refs, stop=stop)
    if expected is not None and any(expected.get(file['path']) != file['sha256'] for file in catalog['files']):
        raise ValueError('native_office_source_changed')
    return catalog


def approve_selection(task, catalog, chosen):
    """Canonicalize the existing selector's result before the backend seals it."""
    from .computer import digest
    from .dsh_native_office import prepare_office
    indices = []
    for item in chosen['scope']:
        matches = [(i, f) for i, f in enumerate(catalog['files'])
                   if f['path'] == item['path'] and f['sha256'] == item['sha256']]
        if len(matches) != 1:
            raise ValueError('native_office_source_changed')
        i, file = matches[0]
        for location in item['locations']:
            matches = [j for j, row in enumerate(file['entries']) if digest(row['at']) == digest(location)]
            if len(matches) != 1:
                raise ValueError('native_office_scope_invalid')
            indices.append((i, matches[0]))
    canonical = office_scope.selection_from_indices(catalog, indices)
    if digest(canonical) != digest(chosen) or not 1 <= len(indices) <= 20:
        raise ValueError('native_office_scope_invalid_or_over_20')
    records = [{'path': entry['path'], 'sha256': entry['sha256']} for entry in chosen['scope']]
    scope = [{'source_id': f'e{i}', 'locations': [{'at': deepcopy(at)} for at in entry['locations']]}
             for i, entry in enumerate(chosen['scope'], 1)]
    return prepare_office(task, records, scope, artifact_refs=chosen['artifact_refs'])


class NativeOfficeControls:
    def __init__(self, panel, parent):
        self.panel = panel
        self.dialog = self.review_request = None
        self.ticket = self.anchor = None
        from .dsh_native_office_proposal_panel import OfficeProposalControls
        self.proposals = OfficeProposalControls(self)
        row = ttk.Frame(parent)
        row.pack(fill='x', pady=4)
        self.button = ttk.Button(row, text='选择办公文件和范围…', command=self.choose)
        self.button.pack(side='left')
        self.proposal_button = ttk.Button(row, text='按指令建议范围（云端）',
                                         command=lambda: self.choose(proposal=True))
        self.proposal_button.pack(side='left', padx=6)
        self.label = tk.StringVar(value='办公编辑请先选文件及位置；提出修改后逐处确认。范围仅用于本次草稿。')
        ttk.Label(row, textvariable=self.label, wraplength=520).pack(side='left', padx=6)

    def binding(self):
        p = self.panel
        return p.source_run, tuple(p.inputs), p.source_kind

    def reset(self):
        self.panel.office_scope = None
        self.ticket = self.anchor = None
        self.proposals.reset()
        self.label.set('办公编辑请先选文件及位置；提出修改后逐处确认。范围仅用于本次草稿。')

    def current(self):
        return (self.ticket is not None and self.panel.draft.unchanged(self.ticket)
                and self.anchor == self.binding())

    def choose(self, *, proposal=False):
        p = self.panel
        if p.running or p.busy() or p.pending_handoff:
            return False
        if proposal and self.proposals.state() is not None:
            return self.proposals.reopen()
        ticket = p.draft.snapshot()
        if not ticket['text'].strip():
            p.status.set('请先输入任务，再选择办公范围。')
            return False
        try:
            choice = p.scope_controls.selection()
        except ValueError:
            p.status.set('本次最多选择两个窗口；请缩小范围。')
            return False
        if choice['sites'] or (choice['windows'] and not getattr(p, 'unified_enabled', lambda: False)()):
            p.status.set('本次办公范围暂不能与网页或窗口范围混用；请清空网页和窗口选择后继续。')
            return False
        files = [path for path in p.inputs if path.suffix.lower() in {'.docx', '.xlsx'}]
        if p.source_run is None and not files:
            files = list(filedialog.askopenfilenames(parent=p.window, title='选择本次允许编辑的办公文件',
                         filetypes=[('Word / Excel', '*.docx *.xlsx')]))
            if not files:
                return False
        self.reset()
        self.ticket, self.anchor = ticket, self.binding()
        if proposal:
            self.proposals.capture()
        source, _, source_kind = self.anchor
        p.status.set('正在本机核验办公来源并列出范围；尚未调用模型。')
        return p._work('office_catalog', lambda: catalog_sources(p.store.base, files,
                       source_run=source, source_kind=source_kind, stop=p.stop_event.is_set))

    def show_catalog(self, catalog):
        from .office_scope_panel import open_scope_selector
        p = self.panel
        if p.closed or p.closing or p.stop_event.is_set() or not self.current():
            p.running = False
            p.on_busy(False)
            self.reset()
            p.status.set('办公范围选择已取消；草稿和来源保留。')
            p._controls()
            return
        if catalog == {'office_source_absent': True}:
            # The verified source remains the task's text/data input. A new
            # Office selection adds explicit edit scope without replacing it.
            p.running = False
            p.on_busy(False)
            p.status.set('当前核验成果没有办公文件；请选择本次允许编辑的文件，原资料来源保留。')
            files = list(filedialog.askopenfilenames(parent=p.window, title='选择本次允许编辑的办公文件',
                         filetypes=[('Word / Excel', '*.docx *.xlsx')]))
            if (not files or p.closed or p.closing or p.stop_event.is_set() or not self.current()):
                self.reset()
                p.status.set('未采用新的办公范围；原草稿和资料来源保留。')
                p._controls()
                return
            p.status.set('正在本机核验所选办公文件；原资料来源保留，尚未调用模型。')
            if not p._work('office_catalog', lambda: catalog_sources(p.store.base, files,
                    stop=p.stop_event.is_set)):
                self.reset()
                p._controls()
            return
        if self.proposals.requested:
            return self.proposals.start(catalog)
        def selected(chosen):
            if p.stop_event.is_set() or not self.current():
                # The selector closes itself immediately after this callback.
                self.dialog = None
                p.running = False
                p.on_busy(False)
                self.reset()
                p.status.set('草稿或来源已改变，未采用办公范围。')
                p._controls()
                return
            self.dialog = None  # The existing selector owns its own destruction.
            p.running = False
            p.on_busy(False)
            p._work('office_scope', lambda: approve_selection(self.ticket['text'], catalog, chosen))
        self.dialog = open_scope_selector(p.window, catalog, selected)
        selector = self.dialog
        def closed(event):
            if event.widget is selector and self.dialog is selector:
                self.dialog = None
                p.running = False
                p.on_busy(False)
                self.reset()
                p.status.set('未选择办公范围；尚未调用模型。')
                p._controls()
        selector.bind('<Destroy>', closed, add='+')

    def accept(self, approved):
        p = self.panel
        if (p.stop_event.is_set() or not self.current()
                or self.proposals.requested and not self.proposals.current()):
            if self.proposals.requested and self.proposals.preserve_deferred_result():
                return
            self.reset()
            p.status.set('草稿或来源已改变，办公范围未采用；请重新选择。')
            return
        p.office_scope = deepcopy(approved)
        self.label.set('办公文件与位置已核验；仅本次草稿有效。每批差异仍需确认。')
        p.status.set('办公范围已准备；点击开始 DSH 任务后，由同一循环观察和提出编辑。')

    def request_review(self, plan):
        from .dsh_gui import Review
        p = self.panel
        request = Review(plan)
        p.messages.put(('office_review', request, None))
        answer = request.wait(p.stop_event)
        if answer is None:
            p.stop_event.set()
        return answer

    def show_review(self, request):
        from .computer_agent import describe
        p = self.panel
        if p.closed or p.closing or p.stop_event.is_set() or request.done.is_set():
            p.stop_event.set()
            request.finish(None)
            return
        self.review_request = request
        win = tk.Toplevel(p.window)
        self.dialog = win
        win.title('Jarvis · DSH 编辑差异确认')
        win.geometry('850x600')
        win.transient(p.window)
        text = tk.Text(win, wrap='word')
        scroll = ttk.Scrollbar(win, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        text.pack(fill='both', expand=True, padx=12, pady=12)
        text.insert('1.0', describe(request.plan))
        text.configure(state='disabled')
        row = ttk.Frame(win)
        row.pack(fill='x', padx=12, pady=(0, 12))
        ttk.Label(row, text='保留原件，只生成编辑副本；90 秒内确认，拒绝则停止。').pack(side='left')
        def decide(approved):
            valid = (approved and not p.stop_event.is_set() and not request.done.is_set()
                     and time.monotonic() < request.deadline)
            if not valid:
                p.stop_event.set()
            request.finish(request.plan['sha256'] if valid else None)
            self.dismiss_review()
            p.status.set('已确认差异，正在生成并核验副本。' if valid else '未批准修改，DSH 正在停止。')
        ttk.Button(row, text='确认这些修改', command=lambda: decide(True)).pack(side='right')
        active = self.panel.agent_desktop_controls.active_task
        if active and active.get('unified_scope'):
            def approve_then_pause():
                if (p.stop_event.is_set() or request.done.is_set() or time.monotonic() >= request.deadline):
                    return decide(False)
                # Persist the pause before releasing this in-flight approval;
                # the current batch finishes, the next mutation cannot start.
                if not p.agent_desktop_controls.pause():
                    return
                decide(True)
            ttk.Button(row, text='确认本批并请求边界暂停', command=approve_then_pause).pack(side='right', padx=6)
        ttk.Button(row, text='拒绝并停止', command=lambda: decide(False)).pack(side='right', padx=6)
        win.protocol('WM_DELETE_WINDOW', lambda: decide(False))
        win.grab_set()
        p.status.set('DSH 等待逐处差异确认，尚未执行这批修改。')

    def dismiss_review(self):
        self.review_request = None
        if self.dialog is not None:
            dialog, self.dialog = self.dialog, None
            if dialog.winfo_exists():
                dialog.destroy()

    def poll(self):
        if self.review_request is not None and (self.review_request.done.is_set()
                or self.panel.stop_event.is_set() or time.monotonic() >= self.review_request.deadline):
            self.review_request.finish(None)
            self.panel.stop_event.set()
            self.dismiss_review()

    def cancel(self):
        p = self.panel
        p.stop_event.set()
        if self.review_request is not None:
            self.review_request.finish(None)
            self.dismiss_review()
        elif self.dialog is not None:
            dialog, self.dialog = self.dialog, None
            if dialog.winfo_exists():
                dialog.destroy()
            p.running = False
            p.on_busy(False)
            self.reset()
            p._controls()
