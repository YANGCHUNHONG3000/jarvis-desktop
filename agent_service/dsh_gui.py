"""Thin Tk bridge: existing sources/ranges, DSH review, existing workspace delivery."""
from copy import deepcopy
from pathlib import Path
import queue
import re
import threading
import time

from . import dsh_gui_run as service, workspace_state
from .computer import ComputerError, TTL, digest, write_new, read_record
from .mixed_tasks_panel import delivery_payload


class Review:
    def __init__(self, plan):
        self.plan = deepcopy(plan)
        self.answer = None
        self.done = threading.Event()
        self.deadline = time.monotonic() + max(0, min(90, plan['prepared_at'] + TTL - time.time() - 2))

    def finish(self, answer):
        if not self.done.is_set():
            self.answer = answer
            self.done.set()

    def wait(self, stopped):
        while not self.done.wait(.1):
            if stopped.is_set() or time.monotonic() >= self.deadline:
                self.finish(None)
        if stopped.is_set() or time.monotonic() >= self.deadline:
            return None
        return self.answer


def merge_outputs(original, selected, current):
    if len(selected) != len(current) or len({r['path'] for r in selected}) != len(selected):
        raise ComputerError('dsh_gui_delivery_invalid')
    replacements = {old['path']: new for old, new in zip(selected, current)}
    if any(old not in original for old in selected):
        raise ComputerError('dsh_gui_delivery_origin_changed')
    return [deepcopy(replacements.get(old['path'], old)) for old in original]


class DshOfficeEntry:
    def __init__(self, *, root, context, workspace_context, busy, on_busy, apply, status, task_base):
        self.root, self.context, self.workspace_context = root, context, workspace_context
        self.busy, self.on_busy, self.apply, self.status, self.task_base = busy, on_busy, apply, status, task_base
        self.messages = queue.Queue()
        self.stopped = threading.Event()
        self.phase, self.closed, self.dialog = 'idle', False, None
        self.review_request = None
        self.run_root, self.last_root = None, None
        self.include_windows, self.window_index = False, None

    def _job(self, kind, operation):
        self.phase = kind
        def work():
            try:
                self.messages.put((kind, operation(), None))
            except Exception as exc:
                self.messages.put((kind, None, str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
        try:
            threading.Thread(target=work, name='dsh-gui-' + kind, daemon=True).start()
        except RuntimeError:
            self._idle()
            self.status('DSH 后台线程未启动，未执行。')

    def _idle(self):
        self.phase = 'idle'
        self.on_busy(False)

    def _source_current(self):
        now = self.context()
        return (not now['unavailable'] and now['records'] == self.snapshot['records']
                and now['binding'] == self.snapshot['binding'])

    def start(self, *, include_windows=False):
        if self.closed or self.phase != 'idle' or self.busy():
            return False
        if type(include_windows) is not bool:
            return False
        snapshot, anchor = deepcopy(self.context()), deepcopy(self.workspace_context())
        if snapshot['unavailable'] or anchor['unavailable'] or not snapshot['instruction'] or not snapshot['records']:
            self.status('请先输入任务并接入已核验的 Word、Excel 成果。')
            return False
        if any(r not in anchor['payload']['records'] for r in snapshot['records']):
            self.status('当前来源不在成果批次中，请先接入成果。')
            return False
        self.snapshot, self.anchor = snapshot, anchor
        self.submitted = deepcopy(anchor['revision'])
        self.include_windows, self.window_index = include_windows, None
        self.stopped = threading.Event()
        self.on_busy(True)
        self.status('DSH：本机核验来源，随后选择范围；尚未调用模型。')
        self._job('prepare', lambda: service.prepare(snapshot['instruction'], snapshot['records'],
            include_windows=include_windows, stop=self.stopped.is_set))
        return True

    def _show_scope(self, data):
        from .office_scope_panel import open_scope_selector
        self.phase = 'scope'
        self.dialog = open_scope_selector(self.root, data['catalog'], self._choose)
        selector = self.dialog
        def closed(event, widget=selector):
            if event.widget is widget and self.phase == 'scope': self.cancel()
        selector.bind('<Destroy>', closed, add='+')

    def _show_windows(self, data):
        import tkinter as tk
        from tkinter import ttk
        from .mixed_tasks_panel import window_label
        if not data.get('windows'):
            self.stopped.set(); self._idle()
            self.status('没有可授权的 Windows 窗口；未调用模型或执行任务。')
            return
        self.phase = 'window'
        win = tk.Toplevel(self.root); self.dialog = win
        win.title('Jarvis · DSH 窗口范围确认'); win.geometry('950x500'); win.transient(self.root)
        row = ttk.Frame(win); row.pack(side='bottom', fill='x', padx=12, pady=10)
        task_frame = ttk.Frame(win); task_frame.pack(fill='x', padx=12, pady=10)
        text = tk.Text(task_frame, wrap='word', height=4)
        scroll = ttk.Scrollbar(task_frame, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y'); text.pack(fill='x', expand=True)
        text.insert('1.0', '本次指令：\n'+self.snapshot['instruction'])
        text.configure(state='disabled')
        ttk.Label(win, text='选择一个实际窗口。只批准原策略允许的选择、展开/收起、聚焦、勾选及查找框输入；不批准发送、删除、付款或登录。',
                  wraplength=920).pack(anchor='w', padx=12)
        ttk.Label(win, text='所选窗口的控件文字会提供给当前已授权的云模型；未选择的窗口不加入本次任务。',
                  wraplength=920).pack(anchor='w', padx=12)
        box = tk.Listbox(win, exportselection=False, selectmode=tk.SINGLE, height=8)
        box.pack(fill='both', expand=True, padx=12, pady=10)
        for window in data['windows']: box.insert('end', window_label(window))
        ttk.Label(win, text='确认后还需选择办公范围；每批文字/单元格修改另行核对差异。陌生弹窗或未知作用停止，不换工具重试。',
                  wraplength=920).pack(anchor='w', padx=12)
        def accept():
            selected = box.curselection()
            if len(selected) != 1:
                self.status('请选择并确认一个窗口；尚未调用模型。'); return
            self._accept_window(data, selected[0])
        ttk.Button(row, text='确认所选窗口范围', command=accept).pack(side='left')
        ttk.Button(row, text='取消', command=self.cancel).pack(side='left', padx=8)
        win.protocol('WM_DELETE_WINDOW', self.cancel); win.grab_set()
        self.status('DSH 等待窗口范围确认；当前仅列出窗口，尚未授权执行。')

    def _accept_window(self, data, index):
        try:
            if (self.phase != 'window' or self.stopped.is_set() or not self._source_current()
                    or type(index) is not int or not 0 <= index < len(data['windows'])):
                self.cancel(); return
            if digest(service.select_window(self.run_root, index)) != digest(data['windows'][index]):
                raise ComputerError('dsh_gui_window_catalog_changed')
            self.window_index = index
            if self.dialog is not None: self.dialog.destroy()
            self.dialog = None
            self._show_scope(data)
        except Exception as exc:
            self.cancel(); self._idle()
            self.status('DSH 窗口范围未批准：'+type(exc).__name__)

    def _choose(self, chosen):
        try:
            if self.phase != 'scope' or self.stopped.is_set() or not self._source_current():
                self.stopped.set(); self._idle()
                return
            if self.include_windows and self.window_index is None:
                self.stopped.set(); self._idle()
                self.status('混合任务缺少窗口范围确认，未调用模型。')
                return
            if sum(len(s['locations']) for s in chosen['scope']) > 20:
                self.status('DSH 每次最多选择 20 个位置；本次未调用模型，请重新缩小范围。')
                self.stopped.set(); self._idle()
                return
            run_root = self.run_root
            write_new(run_root / 'gui-ticket.json', {'records': self.anchor['payload']['records'],
                'submitted': self.submitted, 'source_binding': self.snapshot['binding'],
                'approved_window_index': self.window_index})
            self.status('DSH 正在理解所选范围；提出编辑后会显示逐处差异，确认后执行。')
            options = {'window_index': self.window_index} if self.include_windows else {}
            self._job('run', lambda: service.run(run_root, chosen, self._request_review,
                stop=self.stopped.is_set, **options))
        except Exception as exc:
            # The selector closes itself after this callback; do not destroy it twice.
            self.stopped.set(); self._idle()
            self.status('DSH 范围核验失败，未执行：'+type(exc).__name__)

    def _request_review(self, plan):
        request = Review(plan)
        self.messages.put(('review', request, None))
        answer = request.wait(self.stopped)
        if answer is None:
            self.stopped.set()
        return answer

    def _show_review(self, request):
        import tkinter as tk
        from tkinter import ttk
        from .computer_agent import describe
        if self.closed or self.stopped.is_set() or request.done.is_set() or not self._source_current():
            self.stopped.set(); request.finish(None)
            self.review_request = None
            return
        self.review_request = request
        win = tk.Toplevel(self.root)
        self.dialog = win
        win.title('Jarvis · DSH 编辑差异确认')
        win.geometry('850x600')
        win.transient(self.root)
        text = tk.Text(win, wrap='word')
        scroll = ttk.Scrollbar(win, command=text.yview)
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        text.pack(fill='both', expand=True, padx=12, pady=12)
        text.insert('1.0', 'DSH 外层任务最多 8 次模型调用、600 秒；下方预算是本次 Office 子计划预算。\n\n'
                    + describe(request.plan))
        text.configure(state='disabled')
        row = ttk.Frame(win); row.pack(fill='x', padx=12, pady=(0,12))
        ttk.Label(row, text='只生成编辑副本，保留原件。90 秒内确认；拒绝则停止本轮。').pack(side='left')
        def decide(approved):
            valid = (approved and not self.stopped.is_set() and time.monotonic() < request.deadline
                     and self._source_current())
            if not valid:
                self.stopped.set()
            request.finish(request.plan['sha256'] if valid else None)
            if win.winfo_exists(): win.destroy()
            self.dialog = None
            self.review_request = None
            self.status('已确认差异，正在生成并核验编辑副本。' if valid else '未批准修改，DSH 正在停止。')
        ttk.Button(row, text='确认这些修改', command=lambda: decide(True)).pack(side='right')
        ttk.Button(row, text='拒绝并停止', command=lambda: decide(False)).pack(side='right', padx=6)
        win.protocol('WM_DELETE_WINDOW', lambda: decide(False))
        win.grab_set()
        self.status('DSH 等待逐处差异确认，尚未执行这批修改。')

    def cancel(self):
        self.stopped.set()
        if self.review_request is not None:
            self.review_request.finish(None)
            self.review_request = None
        if self.dialog is not None:
            try: self.dialog.destroy()
            except Exception: pass
            self.dialog = None
        if self.phase in ('scope', 'window', 'resume_scope'): self._idle()
        self.status('已请求停止 DSH；等待当前步骤收尾，不重放未知操作。')

    def close(self):
        self.closed = True
        self.cancel()

    def _deliver(self, checked, *, restore=False):
        office = checked['office']
        desktop = checked.get('desktop')
        if (checked.get('inspect_error')
                or (isinstance(desktop, dict) and desktop.get('blocked'))
                or (checked.get('mode') == 'dsh-gui-mixed'
                    and (type(desktop) is not dict or 'blocked' not in desktop))):
            self._idle()
            self.status('Windows 操作存在未知作用或回执核验失败；已停止交接，原成果保留，不重放操作。')
            return
        if office['blocked_unknown'] or not office['completed_targets']:
            self._idle()
            self.status('没有可接入的已核验修改；原任务和回执已保留。')
            return
        snapshot = deepcopy(self.workspace_context())
        anchor = self.restore_anchor if restore else self.anchor
        if snapshot['unavailable'] or any(snapshot['payload'][k] != anchor['payload'][k]
                                        for k in ('records','source')) or (restore and snapshot['binding'] != anchor['binding']):
            self._idle()
            self.status('当前来源已变化，DSH 成果保留；可点“找回 DSH 成果”，不会覆盖新来源。')
            return
        ticket = read_record(self.last_root / 'gui-ticket.json')
        merged = merge_outputs(ticket['records'], checked['input_records'], office['current_records'])
        # Verified edits do not prove that every requirement in the task was completed.
        payload = delivery_payload(merged, snapshot, None)
        self._job('delivery', lambda: {'snapshot':snapshot, 'verified':workspace_state.verify(payload,self.task_base)})

    def restore(self):
        if self.closed or self.phase != 'idle' or self.busy(): return False
        roots = [p.parent for p in service.BASE.glob('*/result.json')
                 if re.fullmatch('[0-9a-f]{12}', p.parent.name)]
        if not roots:
            self.status('还没有主界面 DSH 任务结果。'); return False
        self.restore_anchor = deepcopy(self.workspace_context())
        if self.restore_anchor['unavailable']:
            self.status('当前来源尚未稳定，未找回 DSH 成果。'); return False
        self.last_root = max(roots,key=lambda p:(p/'result.json').stat().st_mtime_ns)
        self.stopped = threading.Event(); self.on_busy(True)
        self._job('restore', lambda: service.inspect(self.last_root))
        return True

    def continue_latest(self):
        if self.closed or self.phase != 'idle' or self.busy(): return False
        roots = [p.parent for p in service.BASE.glob('*/run-started.json')
                 if re.fullmatch('[0-9a-f]{12}', p.parent.name)]
        if not roots:
            self.status('还没有可核对的 DSH 任务。'); return False
        snapshot, anchor = deepcopy(self.context()), deepcopy(self.workspace_context())
        if snapshot['unavailable'] or anchor['unavailable']:
            self.status('当前来源尚未稳定，未继续任务。'); return False
        self.snapshot, self.anchor = snapshot, anchor
        self.submitted = deepcopy(anchor['revision'])
        self.run_root = max(roots, key=lambda p:(p/'run-started.json').stat().st_mtime_ns)
        self.last_root = self.run_root
        self.stopped = threading.Event(); self.on_busy(True)
        self.status('只读核对原任务和未完成步骤；尚未调用模型。')
        self._job('preview_resume', lambda: service.preview_resume(self.run_root))
        return True

    def _show_resume(self, data):
        import tkinter as tk
        from tkinter import ttk
        from .mixed_tasks_panel import window_label
        from .office_scope_panel import _group, _label
        ticket = read_record(self.run_root / 'gui-ticket.json')
        current = merge_outputs(ticket['records'], data['input_records'], data['office']['current_records'])
        now = self.workspace_context()
        if (self.stopped.is_set() or not self._source_current()
                or now['unavailable'] or now['binding'] != self.anchor['binding']
                or now['payload']['source'] != self.anchor['payload']['source']
                or now['payload']['records'] not in (ticket['records'], current)
                or any(r not in now['payload']['records'] for r in self.snapshot['records'])):
            self.cancel(); self._idle()
            self.status('当前来源不属于原任务，未继续；原任务和新草稿保留。')
            return
        self.phase = 'resume_scope'
        win = tk.Toplevel(self.root); self.dialog = win
        win.title('Jarvis · 确认继续原 DSH 任务'); win.geometry('850x470'); win.transient(self.root)
        text = tk.Text(win, wrap='word'); text.pack(fill='both', expand=True, padx=12, pady=12)
        windows = '\n'.join(window_label(w) for w in data.get('windows', [])) or '无 Windows 窗口授权'
        summary, limits = data['completed_summary'], data['remaining_limits']
        progress = (f"已完成办公位置：{len(summary['office_targets'])} 处；"
                    f"已完成窗口步骤：{len(summary['desktop_stages'])} 步。")
        for target in summary['office_targets']:
            at = target['at']
            entry = {'at':at, 'editable':True}
            kind = 'spreadsheet' if 'sheet' in at else 'document'
            location = _group(entry, kind) + ' · ' + _label(entry, kind)
            progress += f"\n• 办公 {target['source_id']}，{location} → {str(target['after'])[:180]}"
        for stage in summary['desktop_stages']:
            progress += '\n• 窗口：' + str(stage['instruction'])[:500]
        allowance = (f"模型调用剩余 {limits['model_calls']} 次，运行时间剩余 {limits['seconds']:.1f} 秒；"
                     f"办公修改剩余 {limits['office_batches']} 批，窗口操作剩余 {limits['desktop_actions']} 步。")
        text.insert('1.0', '原任务：\n' + data['instruction'] + '\n\n已核验进度：\n'
            + progress + '\n\n原窗口范围：\n' + windows
            + '\n\n整条任务剩余额度：\n' + allowance
            + '\n\n只继续未完成步骤；原记录不覆盖，已完成操作不重复。'
              '未执行的编辑将重新生成差异并另行确认。窗口身份变化、未知作用或证据缺失会停止。'
              '当前草稿保留，本次继续的是上面的原任务。')
        text.configure(state='disabled')
        row = ttk.Frame(win); row.pack(fill='x', padx=12, pady=(0,12))
        ttk.Button(row, text='确认继续未完成步骤', command=lambda:self._accept_resume(data)).pack(side='right')
        ttk.Button(row, text='取消', command=self.cancel).pack(side='right', padx=6)
        win.protocol('WM_DELETE_WINDOW', self.cancel); win.grab_set()
        self.status('原任务可安全续接，请核对已完成步骤和剩余额度。')

    def _accept_resume(self, data):
        try:
            now = self.workspace_context()
            if (self.phase != 'resume_scope' or self.stopped.is_set() or not self._source_current()
                    or any(now[k] != self.anchor[k] for k in ('binding', 'unavailable'))
                    or any(now['payload'][k] != self.anchor['payload'][k] for k in ('records','source'))):
                self.cancel(); self._idle(); return
            if self.dialog is not None: self.dialog.destroy(); self.dialog = None
            run_root = self.run_root
            self.status('继续原任务的剩余步骤；已完成操作不重做。')
            self._job('run', lambda: service.resume(run_root, self._request_review,
                approval=data['token'], stop=self.stopped.is_set))
        except Exception as exc:
            self.cancel(); self._idle()
            self.status('续接审批核验失败，未执行：'+type(exc).__name__)

    def poll(self):
        try:
            self._poll()
        except Exception as exc:
            was_running = self.phase == 'run'
            self.cancel()
            if not was_running: self._idle()
            if not self.closed:
                self.status('DSH 界面核验失败，已停止；成果及回执保留：'+type(exc).__name__)

    def _poll(self):
        if self.review_request and (self.stopped.is_set() or time.monotonic() >= self.review_request.deadline):
            self.cancel()
        while True:
            try: kind, data, error = self.messages.get_nowait()
            except queue.Empty: break
            if kind == 'review':
                self.review_request = data
                self._show_review(data); continue
            if error or self.closed:
                self._idle()
                if not self.closed:
                    reason = {
                        'dsh_gui_continuation_legacy_read_only':'旧任务仅支持只读找回，不能直接续执行',
                        'dsh_gui_continuation_not_paused':'此任务没有可续接的暂停；已完成成果可只读找回',
                        'dsh_gui_continuation_boundary_unproven':'没有证据证明此处尚未执行，不能续接；可只读找回成果',
                        'dsh_gui_continuation_pending_unknown':'上次续接缺少明确结果，禁止再次派发',
                        'dsh_gui_continuation_limit_reached':'原任务累计调用或运行时限已用完，未追加调用',
                        'dsh_gui_continuation_approval_required':'任务证据已变化，原续接确认已失效',
                        'dsh_gui_continuation_resource_scope_changed':'原窗口范围已变化，未继续操作',
                        'dsh_gui_continuation_evidence_changed':'任务证据不完整或已变化，已停止续接',
                        'dsh_gui_continuation_model_unknown':'模型调用的结算证据不完整，未重复调用',
                    }.get(str(error), str(error))
                    self.status('DSH 已停止：'+reason+'；回执保留，未自动重试。')
                continue
            if kind == 'prepare':
                if self.stopped.is_set() or not self._source_current(): self._idle(); continue
                self.run_root = Path(data['root'])
                if self.include_windows: self._show_windows(data)
                else: self._show_scope(data)
            elif kind == 'preview_resume':
                self._show_resume(data)
            elif kind == 'run':
                self.last_root = self.run_root
                if self.stopped.is_set() or data.get('status') != 'finished':
                    self._idle(); self.status('DSH 已停止，原件和回执保留。可找回成果，或点“继续 DSH”核对安全续接条件。')
                else:
                    self._job('check', lambda: service.inspect(self.last_root))
            elif kind in ('check','restore'):
                self._deliver(data,restore=kind=='restore')
            elif kind == 'delivery':
                self._idle()
                if self.stopped.is_set() or self.workspace_context() != data['snapshot']:
                    self.status('当前输入已变化，成果保留，未覆盖；可只读找回。')
                elif self.apply(data['verified']):
                    self.status('已核验修改已接入下一任务；任务文字保留，请核对剩余要求。')
