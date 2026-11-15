"""Explicit, reviewable GUI for the isolated OpenMaus development workbench."""
import copy
import json
from pathlib import Path
import queue
import threading

from . import openmaus_workbench as workbench
from .development_panel import STATES as DEVELOPMENT_STATES


STATES = {**DEVELOPMENT_STATES,
          'queued': '待审任务，尚未分派隔离研发',
          'returned_for_review': '模型候选已返回，等待审阅与实际验证',
          'needs_reconciliation': '已有原任务，等待只读核对',
          'original_rejected': '原研发任务已拒绝，失败记录保留',
          'blocked': '已阻断，原记录保留',
          'reconciled_completed': '原任务成功回包及付费账本已只读核实',
          'reconciled_failed': '原任务失败已核实，失败记录保留'}


ACTIONS = [
    ('dispatch', '批准隔离研发（现有模型费用账本）'), ('admit', '导入禁用候选'),
    ('test', '运行本地测试'), ('review', '记录独立审查'),
    ('trial', '批准原生试运行'), ('resume', '只续未完成步骤'),
    ('verify_live', '核验原生试运行'), ('activate_one', '首次限用 1 次'),
    ('activate_three', '扩展到 3 次'), ('suspend', '停用候选'),
    ('reconcile', '重启后只读核对原任务'), ('handoff', '成果接到下一任务'),
]
ERRORS = {
    'openmaus_operation_failed': '当前操作未完成',
    'openmaus_worker_unavailable': '无法启动本地阶段处理线程',
    'openmaus_evidence_changed': '任务证据已变化，请重新审阅',
    'openmaus_workbench_stale': '当前审阅记录已过期，请刷新后重新审阅',
    'openmaus_workbench_preview_changed': '当前审阅记录已变化，请刷新后重新审阅',
    'openmaus_workbench_action_not_available': '当前证据尚不允许此阶段',
    'openmaus_workbench_independent_review_note_required': '请填写真实独立审阅人及至少20字的审查说明',
}


def _passed(value):
    return value is True or isinstance(value, dict) and value.get('passed') is True


def allowed_actions(view):
    if not view or not view.get('token'):
        return []
    actions = [name for name, _ in ACTIONS if name in view.get('actions', [])]
    stages = (view.get('proposal') or {}).get('stages', {})
    if not _passed(stages.get('offline')) or _passed(stages.get('review')):
        actions = [action for action in actions if action != 'review']
    return actions


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def reconciliation_status(result):
    state = (result or {}).get('state')
    return {'reconciled_completed': '只读核对成功：原任务成功回包及付费账本已核实，未重新派发。',
            'reconciled_failed': '只读核对完成：原失败已核实并保留，未重新派发。',
            'blocked': '只读核对受阻：证据不足、变化或作用未知，保持阻断。'}.get(
                state, '只读核对未形成明确结果，保持原记录，请核查证据。')


def describe(view):
    if not view:
        return '选择已核验能力缺口或已有隔离研发任务。刷新及打开面板只读取记录，不会重新派发。'
    lines = ['原任务：' + str(view.get('instruction', '')),
             '状态：' + STATES.get(view.get('state'), str(view.get('state', '未知'))),
             '任务目录：' + str(view.get('task_root', ''))]
    if view.get('job_root'):
        lines.append('隔离研发记录：' + str(view['job_root']))
    if view.get('reason'):
        lines.append('说明：' + str(view['reason']))
    reconciliation = view.get('reconciliation')
    if reconciliation is not None:
        lines.extend(['', reconciliation_status(reconciliation),
                      '核对状态：' + STATES.get(reconciliation.get('state'), str(reconciliation.get('state', '未知')))])
        for key, label in [('reason', '核对说明'), ('reason_code', '核对代码'),
                           ('next_action', '后续操作'), ('evidence_root', '核对证据')]:
            if reconciliation.get(key):
                lines.append(label + '：' + str(reconciliation[key]))
        if reconciliation.get('api_calls') is not None:
            lines.append('本次只读核对模型调用：' + str(reconciliation['api_calls']))
    candidate = view.get('candidate')
    if candidate:
        lines.extend(['', '候选声明（未通过门禁前保持禁用）：',
                      _json(candidate.get('manifest', {})),
                      '作用范围：' + str(candidate.get('effect', '')),
                      '模型建议的测试计划（不代表实际测试通过）：',
                      _json(candidate.get('test_plan', []))])
    proposal = view.get('proposal')
    if proposal:
        manifest = proposal.get('manifest') or {}
        lines.extend(['', f"受审方案：{manifest.get('name', '')} · 版本 {manifest.get('version', '')}",
                      '方案阶段：' + STATES.get(proposal.get('state'), str(proposal.get('state', '未知')))])
        for key, label in [('offline', '实际本地测试'), ('review', '独立审查'),
                           ('live', '原生试运行核验'), ('activation', '限次启用')]:
            value = proposal.get('stages', {}).get(key)
            lines.append(label + '：' + ('已通过' if _passed(value) else '尚未通过'))
        for key in ('test_result', 'offline_result'):
            value = view.get(key, proposal.get(key))
            if value is not None:
                lines.extend(['实际测试记录：', _json(value)])
        if proposal.get('remaining_runs') is not None:
            lines.append('本阶段剩余次数：' + str(proposal['remaining_runs']))
        if proposal.get('reason'):
            lines.append('阶段说明：' + str(proposal['reason']))
    lines.extend(['', '每个按钮只批准当前已显示的阶段；证据变化会拒绝旧审批。',
                  '独立审查须由真实审阅人填写；模型测试计划不能代替本地测试。',
                  '重启后只读核对原 task；已付费、作用不明或已完成的步骤不会自动重新派发。',
                  '成果交接保留下一任务草稿，不会自动开始下一任务。'])
    return '\n'.join(lines)


class OpenMausPanel:
    def __init__(self, root, *, base, store, jobs_root, external_busy=lambda: False,
                 on_busy=lambda value: None, on_artifacts=lambda records: None):
        import tkinter as tk
        from tkinter import ttk
        self.base, self.store, self.jobs_root = Path(base), Path(store), Path(jobs_root)
        self.external_busy, self.on_busy, self.on_artifacts = external_busy, on_busy, on_artifacts
        self.running = self.closed = False
        self.kind = None
        self.stop_event = threading.Event()
        self.messages = queue.Queue()
        self.entries, self.entry, self.view = [], None, None
        self.window = tk.Toplevel(root)
        self.window.title('Jarvis · OpenMaus 隔离研发')
        self.window.geometry('1020x730')
        self.window.minsize(860, 620)
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        body = ttk.Frame(self.window, padding=12)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='审阅原任务、候选与实际验证记录，再明确批准下一阶段。已有成功子任务和父失败记录分别保留。',
                  wraplength=970).pack(anchor='w')
        self.requests = ttk.Combobox(body, state='readonly')
        self.requests.pack(fill='x', pady=6)
        self.requests.bind('<<ComboboxSelected>>', self.select_entry)
        self.detail = tk.Text(body, wrap='word', state='disabled', height=20)
        self.detail.pack(fill='both', expand=True)
        review = ttk.Frame(body)
        review.pack(fill='x', pady=6)
        ttk.Label(review, text='真实独立审阅人：').pack(side='left')
        self.reviewer = ttk.Entry(review, width=20)
        self.reviewer.pack(side='left')
        ttk.Label(review, text='审查说明：').pack(side='left', padx=(8, 0))
        self.note = ttk.Entry(review)
        self.note.pack(side='left', fill='x', expand=True)
        self.buttons = {}
        for group in (ACTIONS[:6], ACTIONS[6:]):
            bar = ttk.Frame(body)
            bar.pack(fill='x', pady=2)
            for action, label in group:
                button = ttk.Button(bar, text=label, state='disabled', command=lambda a=action: self.run(a))
                button.pack(side='left', padx=(0, 4))
                self.buttons[action] = button
        bar = ttk.Frame(body)
        bar.pack(fill='x', pady=4)
        self.refresh_button = ttk.Button(bar, text='刷新记录（只读）', command=self.refresh)
        self.refresh_button.pack(side='left')
        self.stop_button = ttk.Button(bar, text='停止原生试运行', state='disabled', command=self.stop)
        self.stop_button.pack(side='left', padx=5)
        self.status = tk.StringVar(value='正在读取隔离研发记录……')
        ttk.Label(body, textvariable=self.status, wraplength=970).pack(anchor='w')
        self.poll_id = self.window.after(100, self.poll)
        self.show()
        self.refresh()

    def lift(self):
        if not self.closed:
            self.window.deiconify()
            self.window.lift()

    def _busy(self):
        return self.running or bool(self.external_busy())

    def controls(self):
        busy = self._busy()
        self.requests.configure(state='disabled' if busy else 'readonly')
        self.refresh_button.configure(state='disabled' if busy else 'normal')
        for widget in (self.reviewer, self.note):
            widget.configure(state='disabled' if busy else 'normal')
        actions = allowed_actions(self.view)
        for name, button in self.buttons.items():
            button.configure(state='normal' if not busy and name in actions else 'disabled')
        self.stop_button.configure(state='normal' if self.running and self.kind in {'trial', 'resume'} else 'disabled')

    def show(self):
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', describe(self.view))
        self.detail.configure(state='disabled')
        self.controls()

    def start(self, kind, work):
        if self.closed or self._busy():
            self.status.set('已有任务在运行，请等待后再操作。')
            self.controls()
            return False
        self.running, self.kind = True, kind
        self.stop_event.clear()
        self.on_busy(True)
        self.controls()
        self.status.set('正在只读核对记录……' if kind in {'list', 'inspect', 'reconcile'} else '正在处理已批准的阶段，请等待回执。')
        def worker():
            try:
                self.messages.put((kind, work(), None))
            except Exception as exc:
                import re
                code = str(exc)
                if not re.fullmatch(r'[a-z][a-z0-9_]{0,100}', code):
                    code = 'openmaus_operation_failed'
                self.messages.put((kind, None, code))
        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception:
            self.messages.put((kind, None, 'openmaus_worker_unavailable'))
        return True

    def refresh(self):
        return self.start('list', lambda: workbench.list_entries(self.base, self.store, self.jobs_root))

    def select_entry(self, _=None):
        index = self.requests.current()
        if not 0 <= index < len(self.entries):
            return
        entry = copy.deepcopy(self.entries[index])
        # The visible selection must never keep approval buttons from the previous entry.
        self.entry, self.view = entry, None
        self.show()
        self.start('inspect', lambda: workbench.inspect_entry(entry, self.base, self.store, self.jobs_root))

    def run(self, action):
        if self.closed or self._busy():
            self.status.set('已有任务在运行，请等待后再批准阶段。')
            self.controls()
            return
        if not self.entry or action not in allowed_actions(self.view):
            return
        reviewer, note = self.reviewer.get().strip(), self.note.get().strip()
        if action == 'review' and (not reviewer or len(note) < 20):
            self.status.set('请填写真实独立审阅人和至少20字的审查说明，再记录审查；此按钮不会自动进行独立审查。')
            return
        entry, token = copy.deepcopy(self.entry), self.view['token']
        self.start(action, lambda: workbench.execute(
            entry, action, token, self.base, self.store, self.jobs_root,
            reviewer=reviewer, note=note,
            stop=self.stop_event.is_set if action in {'trial', 'resume'} else None))

    def stop(self):
        if self.running and self.kind in {'trial', 'resume'}:
            self.stop_event.set()
            self.status.set('已请求在安全步骤边界停止原生试运行，等待回执保存。')

    def poll(self):
        if self.closed:
            return
        try:
            kind, result, error = self.messages.get_nowait()
        except queue.Empty:
            self.controls()
        else:
            self.running, self.kind = False, None
            self.on_busy(False)
            if error:
                self.view = None
                self.status.set('未完成：' + ERRORS.get(error, '当前阶段未通过核验') + '（' + error +
                                '）。旧记录保留；请刷新重新核对，旧审批已清除。')
                self.show()
            elif kind == 'list':
                previous = (self.entry or {}).get('entry_id')
                self.entries = result or []
                self.requests.configure(values=[str(entry.get('label', entry.get('entry_id', '未命名记录')))
                                                for entry in self.entries])
                self.entry = self.view = None
                self.show()
                if self.entries:
                    index = next((i for i, entry in enumerate(self.entries) if entry.get('entry_id') == previous), 0)
                    self.requests.current(index)
                    self.select_entry()
                else:
                    self.requests.set('')
                    self.status.set('暂无已核验能力缺口或隔离研发记录。')
            else:
                self.view = result
                # A dispatch may turn a gap entry into a newly persisted job.
                # Pin subsequent approvals to the returned job, never the old gap.
                current = (result or {}).get('entry')
                if current:
                    self.entry = copy.deepcopy(current)
                    index = next((i for i, entry in enumerate(self.entries)
                                  if entry.get('entry_id') == current.get('entry_id')), None)
                    if index is None:
                        self.entries.append(copy.deepcopy(current))
                        index = len(self.entries) - 1
                    else:
                        self.entries[index] = copy.deepcopy(current)
                    self.requests.configure(values=[str(entry.get('label', entry.get('entry_id', '未命名记录')))
                                                    for entry in self.entries])
                    self.requests.current(index)
                if kind == 'reconcile':
                    self.status.set(reconciliation_status((result or {}).get('reconciliation')))
                else:
                    self.status.set('只读记录已加载；请选择当前可批准的阶段。' if kind == 'inspect' else
                                    '阶段处理完成，以下为重新核验后的记录。')
                self.show()
                if kind == 'handoff' and (result or {}).get('handoff_records'):
                    if self.external_busy():
                        self.status.set('成果已核验；主界面正忙，请空闲后再次点击成果交接。')
                    else:
                        try:
                            self.on_artifacts(result['handoff_records'])
                            self.status.set('成果已接入下一任务，现有草稿保留；未自动开始任务。')
                        except Exception:
                            self.status.set('成果文件保留；交接或工作区保存未完成，当前草稿保留。可重试交接或在主界面保存。')
        self.poll_id = self.window.after(100, self.poll)

    def close(self):
        if self.running:
            if self.kind in {'trial', 'resume'}:
                self.stop()
            else:
                self.status.set('当前阶段正在保存记录，请等待完成后再关闭。')
            return
        self.closed = True
        if self.poll_id:
            self.window.after_cancel(self.poll_id)
        self.window.destroy()
