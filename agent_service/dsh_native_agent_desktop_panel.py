"""Explicit per-task agent-desktop selection in the existing native DSH panel."""
from copy import deepcopy
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk


def discover_windows():
    """Import the optional runtime only after an explicit user request."""
    from .dsh_native_agent_desktop import discover_windows as discover
    return discover()


def prepare_scope(task, windows, document_paths=None, **options):
    from .dsh_native_agent_desktop import prepare_scope as prepare
    return prepare(task, windows, document_paths=document_paths, **options)


def window_profile(window):
    app = Path(str(window.get('app_name', '')).replace('\\', '/')).name.casefold()
    if app in {'explorer', 'explorer.exe', 'windows explorer'}:
        return 'explorer'
    if app in {'wps', 'wps.exe', 'et', 'et.exe'}:
        return 'wps'
    if app in {'calculatorapp', 'calculatorapp.exe', 'calculator', 'calculator.exe', 'calc', 'calc.exe'}:
        return 'calculator'
    return None


def scope_summary(scope):
    lines = []
    profile = scope.get('capability_profile')
    if profile:
        detail = '；标准模式算术控件，结果另核。' if profile['observation'] == 'calculator-controls-v1' else '；所属菜单只读。'
        lines.append('执行模式：' + profile['execution_mode'] + detail + '后台能力按动作核验。')
    for window in scope.get('windows', []):
        lines.append(f"{window.get('title', '')}\n窗口 {window.get('id', '')} · {window.get('app_name', '')} · PID {window.get('pid', '')}\n进程实例 {window.get('process_instance', '')}")
    documents = scope.get('document_paths') or scope.get('documents') or {}
    if isinstance(documents, dict):
        for key, value in documents.items():
            lines.append('文档绑定 ' + str(key) + '：' + str(value))
    elif isinstance(documents, list):
        lines.extend('文档绑定：' + str(value) for value in documents)
    return '\n\n'.join(lines) or '原范围详情由任务记录保存；续接前将再次核验。'


class NativeAgentDesktopControls:
    def __init__(self, panel, parent, *, discover_factory=discover_windows, scope_factory=prepare_scope):
        self.panel = panel
        self.discover_factory, self.scope_factory = discover_factory, scope_factory
        self.dialog = self.resume_dialog = None
        self.approved = self.ticket = self.anchor = self.active_task = None
        self.pause_requested = False
        row = ttk.Frame(parent)
        row.pack(fill='x', pady=3)
        self.button = ttk.Button(row, text='agent-desktop 隔离试用…', command=self.choose)
        self.button.pack(side='left')
        self.pause_button = ttk.Button(row, text='边界暂停', command=self.pause, state='disabled')
        self.pause_button.pack(side='left', padx=5)
        self.resume_button = ttk.Button(row, text='继续原任务…', command=self.review_resume, state='disabled')
        self.resume_button.pack(side='left')
        self.label = tk.StringVar(value='默认关闭；仅本次选择的窗口获得试用范围。')
        ttk.Label(row, textvariable=self.label, wraplength=350).pack(side='left', padx=6)

    def binding(self):
        p = self.panel
        return p.source_run, tuple(p.inputs), p.source_kind

    def reset(self):
        self.approved = self.ticket = self.anchor = None
        if self.active_task and self.panel.running:
            self._active_label()
        else:
            self.label.set('默认关闭；仅本次选择的窗口获得试用范围。')

    def _active_label(self):
        if self.active_task.get('unified_scope'):
            self.label.set('正在执行：DSH 统一办公与资源管理器；仅本任务批准范围。')
            return
        scope = self.active_task['agent_desktop_scope']
        mode = scope.get('capability_profile', {}).get('execution_mode', '旧试用模式，后台未核')
        names = '、'.join(w.get('title', w.get('id', '')) for w in scope.get('windows', []))
        self.label.set('正在执行：' + mode + '；' + names + '。此范围不授予下一任务。')

    def selection(self):
        if self.approved is None:
            return None
        if not self.panel.draft.unchanged(self.ticket) or self.binding() != self.anchor:
            self.reset()
            raise ValueError('native_agent_desktop_draft_or_source_changed')
        return deepcopy(self.approved)

    def controls(self, ready):
        p = self.panel
        self.button.configure(state='normal' if ready else 'disabled')
        active = bool(p.running and self.active_task and not self.pause_requested
                      and (self.active_task.get('agent_desktop_scope') or self.active_task.get('unified_scope')) and not p.closing)
        self.pause_button.configure(state='normal' if active else 'disabled')
        record = p.record
        resumable = bool(ready and record and record.get('status') == 'paused'
                         and record.get('resume_available') is True and (record.get('agent_desktop_scope') or record.get('unified_scope')))
        self.resume_button.configure(state='normal' if resumable else 'disabled')

    def prepared(self, record):
        had_active = self.active_task is not None
        self.active_task = deepcopy(record) if (record.get('agent_desktop_scope') or record.get('unified_scope')) else None
        self.pause_requested = False
        if self.active_task:
            self._active_label()
        elif had_active:
            self.label.set('本次执行已结束；新任务需重新选择范围。')

    def choose(self):
        p = self.panel
        if p.running or p.busy() or p.pending_handoff or p.closed or p.closing:
            return False
        ticket = p.draft.snapshot()
        if not ticket['text'].strip():
            p.status.set('请先输入任务，再选择 agent-desktop 的本次窗口。')
            return False
        try:
            old = p.scope_controls.selection()
        except ValueError:
            p.status.set('请先清空旧网页和窗口范围，再使用隔离试用。')
            return False
        if old['sites'] or old['windows'] or old.get('web_interaction') or p.office_scope is not None:
            p.status.set('agent-desktop 暂不能与旧网页、窗口或办公范围混用；请先明确清空这些范围。')
            return False
        if self.dialog is not None:
            self.dialog.lift()
            return False
        self.reset()
        self.ticket, self.anchor = ticket, self.binding()
        dialog = self.dialog = tk.Toplevel(p.window)
        dialog.title('本次 agent-desktop 隔离试用范围')
        dialog.geometry('760x640')
        dialog.transient(p.window)
        dialog.protocol('WM_DELETE_WINDOW', self.close_dialog)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='仅选择已显示的资源管理器、WPS 或计算器窗口（最多两个；计算器须单独选择）。部分语义操作会影响前台；最小化或身份变化会拒绝。'
                  '不会自动继承到下一任务。WPS 必须绑定当前文档的完整路径。', wraplength=710).pack(anchor='w')
        self.execution_mode = tk.StringVar(value='background_required')
        ttk.Label(frame, text='执行模式：严格后台会在派发前拒绝未证明能保持前台的写操作。', wraplength=710).pack(anchor='w')
        ttk.Combobox(frame, textvariable=self.execution_mode, values=('background_required', 'foreground_allowed'), state='readonly').pack(fill='x')
        self.window_list = tk.Listbox(frame, height=8, selectmode='multiple', exportselection=False)
        self.window_list.pack(fill='both', expand=True, pady=8)
        self.window_list.bind('<<ListboxSelect>>', self.update_documents)
        self.document_frame = ttk.LabelFrame(frame, text='所选 WPS 窗口的文档绑定', padding=6)
        self.document_frame.pack(fill='x')
        self.document_vars, self.available = {}, []
        self.dialog_status = tk.StringVar(value='正在只读识别窗口；尚未调用模型。')
        ttk.Label(frame, textvariable=self.dialog_status, wraplength=710).pack(anchor='w', pady=6)
        row = ttk.Frame(frame)
        row.pack(fill='x')
        self.accept_button = ttk.Button(row, text='采用本次范围', command=self.accept_selection, state='disabled')
        self.accept_button.pack(side='left')
        ttk.Button(row, text='关闭试用并清空', command=self.clear_selection).pack(side='left', padx=6)
        dialog.grab_set()
        p.status.set('正在只读识别 agent-desktop 可选窗口；未点击或输入。')
        if not p._work('agent-desktop-windows', self.discover_factory):
            self.close_dialog()
            return False
        return True

    def show_windows(self, windows):
        if self.dialog is None:
            return
        p = self.panel
        if p.closed or p.closing or p.stop_event.is_set() or not p.draft.unchanged(self.ticket) or self.anchor != self.binding():
            self.close_dialog()
            self.reset()
            p.status.set('选择已取消或草稿来源已改变；未采用试用范围。')
            return
        self.available = [deepcopy(window) for window in windows if window_profile(window)
                          and not window.get('minimized') and window.get('visible', True)]
        self.window_list.delete(0, 'end')
        for window in self.available:
            self.window_list.insert('end', f"{window.get('title', '')} · {window.get('app_name', '')} · {window.get('id', '')}")
        self.dialog_status.set('选择最多两个窗口；WPS 路径须对应当前文档。未选择时试用保持关闭。'
                               if self.available else '没有符合范围的已显示 Explorer/WPS/计算器窗口。')
        self.accept_button.configure(state='normal' if self.available else 'disabled')

    def update_documents(self, _event=None):
        for child in self.document_frame.winfo_children():
            child.destroy()
        indexes = self.window_list.curselection()
        if len(indexes) > 2:
            self.dialog_status.set('本次最多两个窗口，请缩小选择。')
            return
        for index in indexes:
            window = self.available[index]
            if window_profile(window) != 'wps':
                continue
            key = window['id']
            variable = self.document_vars.setdefault(key, tk.StringVar(value=''))
            row = ttk.Frame(self.document_frame)
            row.pack(fill='x', pady=3)
            ttk.Label(row, text=window.get('title', ''), wraplength=170).pack(side='left')
            ttk.Entry(row, textvariable=variable).pack(side='left', fill='x', expand=True, padx=5)
            def pick(var=variable):
                chosen = filedialog.askopenfilename(parent=self.dialog, title='绑定此 WPS 窗口当前文档',
                    filetypes=[('Word / Excel', '*.docx *.xlsx'), ('所有文件', '*.*')])
                if chosen:
                    var.set(chosen)
            ttk.Button(row, text='选择文档…', command=pick).pack(side='left')

    def accept_selection(self):
        p = self.panel
        if p.running or p.busy() or self.dialog is None:
            return False
        if not p.draft.unchanged(self.ticket) or self.anchor != self.binding():
            self.close_dialog()
            self.reset()
            p.status.set('草稿或来源已改变；请重新选择隔离试用范围。')
            return False
        indexes = self.window_list.curselection()
        if not 1 <= len(indexes) <= 2:
            self.dialog_status.set('请选择一至两个窗口。')
            return False
        windows = [deepcopy(self.available[index]) for index in indexes]
        calculator = any(window_profile(w) == 'calculator' for w in windows)
        if calculator and len(windows) != 1:
            self.dialog_status.set('计算器本次须单独选择；不混用文档或其它窗口。')
            return False
        document_paths = {}
        for window in windows:
            if window_profile(window) == 'wps':
                variable = self.document_vars.get(window['id'])
                value = variable.get().strip() if variable else ''
                if not value or not Path(value).is_absolute():
                    self.dialog_status.set('请为每个 WPS 窗口选择当前文档的完整路径。')
                    return False
                document_paths[window['id']] = value
        mode = self.execution_mode.get()
        if mode not in {'background_required', 'foreground_allowed'}:
            self.dialog_status.set('请选择明确的执行模式。')
            return False
        self.approved = {'windows': windows, 'document_paths': document_paths,
                         'observation_profile': 'calculator-controls-v1' if calculator else 'owned-menu-v1', 'execution_mode': mode}
        self.label.set('仅下次提交：' + '、'.join(window.get('title', '') for window in windows))
        self.close_dialog()
        p.status.set('已选择本次隔离试用范围；开始时再次核验身份。不会自动开启到下一任务。')
        return True

    def clear_selection(self):
        self.reset()
        self.close_dialog()

    def close_dialog(self):
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None

    def pause(self):
        p = self.panel
        if not p.running or not self.active_task or not (self.active_task.get('agent_desktop_scope') or self.active_task.get('unified_scope')) or self.pause_requested:
            return False
        try:
            if self.active_task.get('unified_scope'):
                p.store.pause_unified(self.active_task['id'])
            else:
                p.store.pause_agent_desktop(self.active_task['id'])
        except Exception:
            p.status.set('暂停请求未保存；原运行未被杀死，请查看任务回执。')
            return False
        self.pause_requested = True
        self.pause_button.configure(state='disabled')
        p.status.set('已请求边界暂停；当前调用与记账收完后停在下次模型请求前，不重放动作。')
        return True

    def review_resume(self):
        p = self.panel
        record = p.record
        if (p.running or p.busy() or p.closed or p.closing or p.pending_handoff or not record
                or record.get('status') != 'paused' or record.get('resume_available') is not True
                or not (record.get('agent_desktop_scope') or record.get('unified_scope'))):
            return False
        if self.resume_dialog is not None:
            self.resume_dialog.lift()
            return False
        dialog = self.resume_dialog = tk.Toplevel(p.window)
        dialog.title('确认继续原 DSH 任务')
        dialog.geometry('720x500')
        dialog.transient(p.window)
        def close():
            if self.resume_dialog is not None:
                self.resume_dialog.destroy()
                self.resume_dialog = None
        dialog.protocol('WM_DELETE_WINDOW', close)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='仅续接下列已暂停任务的原范围；已完成动作不重放，当前新草稿保留。身份或文档变化时拒绝续接。', wraplength=670).pack(anchor='w')
        preview = tk.Text(frame, height=16, wrap='word')
        preview.pack(fill='both', expand=True, pady=8)
        scope = record.get('unified_scope')
        if scope:
            import json
            summary = ('原办公范围；只续未完成步骤。\n' +
                       json.dumps({'files': scope['office']['records'], 'locations': scope['office']['scope'],
                                   'windows': scope['windows']['windows']}, ensure_ascii=False, indent=2))
        else:
            summary = scope_summary(record['agent_desktop_scope'])
        preview.insert('1.0', '任务：' + str(record.get('task', '')) + '\n\n' + summary)
        preview.configure(state='disabled')
        task_id = record['id']
        def confirmed():
            if self.resume(task_id):
                close()
        ttk.Button(frame, text='确认续接原任务', command=confirmed).pack(side='left')
        ttk.Button(frame, text='取消', command=close).pack(side='left', padx=6)
        dialog.grab_set()
        return True

    def resume(self, task_id):
        p = self.panel
        record = p.record
        if (p.running or p.busy() or p.pending_handoff or p.closed or p.closing or not record
                or record.get('id') != task_id or record.get('status') != 'paused'
                or record.get('resume_available') is not True or not (record.get('agent_desktop_scope') or record.get('unified_scope')) or not p.save()):
            return False
        def work():
            prepared = (p.store.prepare_unified_resume(task_id) if record.get('unified_scope') else
                        p.store.prepare_agent_desktop_resume(task_id))
            p.messages.put(('prepared', prepared, None))
            return p.store.execute(prepared['id'], stop_event=p.stop_event,
                                   **({'review': p._request_review} if record.get('unified_scope') else {}))
        started = p._work('agent-desktop-resume', work)
        if started:
            self.reset()
            p.status.set('正在原范围内核验并续接暂停任务；新草稿保留，已完成动作不重放。')
        return started

    def close(self):
        self.close_dialog()
        if self.resume_dialog is not None:
            self.resume_dialog.destroy()
            self.resume_dialog = None
