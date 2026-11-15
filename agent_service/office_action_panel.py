"""Scoped native Office actions, with explicit review and retained task identity."""
from copy import deepcopy
import json
from pathlib import Path
import queue
import threading

from .computer import ROOT, read_record
from . import office_action_batch as batch, office_action_planner as planner

BASE = ROOT / 'data' / 'office_action_batches'


def display(view, manifest):
    status = {'review': '请核对完整范围，确认后连续执行。', 'ready': '可继续剩余步骤。',
              'paused': '已在步骤间暂停；继续时不重做已核验步骤。',
              'complete': '全部步骤已核验；成果可直接用于下一任务。',
              'unknown': '上一步作用尚未确认，已阻止重复执行。',
              'clarify': '指令需要澄清，尚未执行。', 'unsupported': '当前动作范围无法完整处理指令。',
              'pending': '上次规划结果未知，不能自动重试。'}.get(view.get('state'), '待规划')
    lines = [status]
    if (manifest or {}).get('origin', {}).get('kind') == 'saved_recheck':
        lines.append('首步仅对已保存副本做原生只读复核，不重写、不重排；旧失败记录保留。')
    if view.get('reason'):
        lines.append(view['reason'])
    for i, step in enumerate((manifest or {}).get('steps', [])):
        done = i < view.get('next_index', 0)
        args = step['args']
        if step['op'] == 'xlsx_sort':
            detail = f"Excel {args['sheet']}!{args['range']}，按 {args['key']} 列{'升序' if args['order']=='ascending' else '降序'}排列整行；" + ('首行为标题' if args['header'] else '无标题行')
        elif step['op'] == 'xlsx_filter':
            detail = f"Excel {args['sheet']}!{args['range']}，{args['field']} 列精确筛选 {args['value']!s}；范围内不匹配行会隐藏，公式保留"
        else:
            detail = f"Word 第 {args['table_index']+1} 张表，整体{'居中' if args['alignment']=='center' else '左对齐' if args['alignment']=='left' else '右对齐'}；保留文字、合并和嵌套结构"
        lines.append(f"{i+1}. {'已核验，不重做' if done else '待执行'} · {step['source']} · {detail}")
    for item in view.get('outputs', (manifest or {}).get('sources', [])):
        lines.append(f"{item['id']} · {item['path']}")
    return '\n\n'.join(lines)


class OfficeActionPanel:
    def __init__(self, *, root, context, busy, on_busy, status, backend_factory=None,
                 workspace_context=None, edit_apply=None, task_base=None):
        self.root, self.context, self.busy, self.on_busy, self.status = root, context, busy, on_busy, status
        self.backend_factory = backend_factory
        self.workspace_context, self.edit_apply, self.task_base = workspace_context, edit_apply, task_base
        self.dialog = self.task = self.planning = None
        self.sources = []
        self.parent_batch = None
        self.submitted_instruction = None
        self.submitted_workspace = None
        self.submitted_ticket = None
        self.view, self.manifest = {}, {}
        self.running = self.closed = False
        self.stop = threading.Event()
        self.messages = queue.Queue()
        self.root.after(100, self.poll)

    def _show(self):
        import tkinter as tk
        from tkinter import ttk
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.deiconify(); self.dialog.lift(); return
        self.dialog = tk.Toplevel(self.root)
        self.dialog.title('Jarvis · 办公连续操作')
        self.dialog.geometry('1040x750')
        self.dialog.protocol('WM_DELETE_WINDOW', self.hide)
        ttk.Label(self.dialog, text='复用当前成果：Excel 排序、精确值筛选，Word 表格对齐。先预览范围，再连续执行。').pack(anchor='w', padx=12, pady=8)
        self.instruction = tk.Text(self.dialog, height=4, wrap='word')
        self.instruction.pack(fill='x', padx=12)
        from .instruction_draft import InstructionDraft
        self.instruction_draft = InstructionDraft(self.instruction)
        row = ttk.Frame(self.dialog); row.pack(fill='x', padx=12, pady=8)
        self.buttons = {}
        for name, text, command in [('plan', '生成范围预览（云端）', self.plan), ('approve', '确认范围并连续执行', self.execute),
                                    ('resume', '继续未完成步骤', self.execute), ('stop', '完成当前步后暂停', self.stop.set),
                                    ('recover', '复核未派发步骤并续接', self.recover),
                                    ('recheck', '只读复核已保存副本', self.recheck),
                                    ('next', '成果接到下一任务', self.next_task)]:
            self.buttons[name] = ttk.Button(row, text=text, command=command)
            self.buttons[name].pack(side='left', padx=(0, 6))
        self.pause = tk.BooleanVar(value=False)
        if self.edit_apply is not None:
            self.buttons['edit'] = ttk.Button(self.dialog, text='接入文字／单元格编辑', command=self.edit_task)
            self.buttons['edit'].pack(anchor='w', padx=12, pady=(0, 6))
        ttk.Checkbutton(self.dialog, text='验收：完成下一步后暂停', variable=self.pause).pack(anchor='w', padx=12)
        self.label = tk.StringVar()
        ttk.Label(self.dialog, textvariable=self.label, wraplength=990).pack(anchor='w', padx=12, pady=6)
        self.detail = tk.Text(self.dialog, wrap='word', height=28)
        self.detail.pack(fill='both', expand=True, padx=12, pady=8)
        self.render()

    def render(self):
        if not self.dialog or not self.dialog.winfo_exists(): return
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', display(self.view, self.manifest))
        self.detail.configure(state='disabled')
        state = self.view.get('state')
        allowed = {'plan': not self.task and bool(self.sources), 'approve': state == 'review',
                   'resume': state in {'ready', 'paused'}, 'stop': self.running, 'next': state == 'complete',
                   'recover': state == 'unknown' and self.task is not None}
        allowed['recheck'] = allowed['recover']
        allowed['edit'] = bool(self.edit_apply and (state == 'complete' or
                               (self.parent_batch and not self.task and not self.planning)))
        for name, button in self.buttons.items():
            button.configure(state='normal' if allowed[name] and (name == 'stop' or not self.running) else 'disabled')

    def _launch(self, operation):
        if self.closed or self.running or self.busy(): return False
        self._show(); self.stop.clear(); self.running = True; self.on_busy(True)
        self.label.set('正在核验；原文件保留，步骤结果不明确时会停止。')
        self.render()
        def work():
            try: self.messages.put((operation(), None))
            except Exception as exc:
                code = str(exc)
                safe = code if code.isascii() and code.replace('_', '').isalnum() and len(code) < 100 else type(exc).__name__
                self.messages.put((None, safe))
        try:
            threading.Thread(target=work, daemon=True, name='office-actions').start()
        except Exception:
            self.running = False; self.on_busy(False)
            self.label.set('后台线程未启动，任务和草稿已保留。'); self.render()
            return False
        return True

    def new(self):
        if self.running or self.busy(): return False
        if self.task or self.planning or (self.dialog and self.dialog.winfo_exists() and self.instruction.get('1.0', 'end').strip()):
            self._show()
            self.status('已有任务或新草稿已保留；请先处理当前办公连续操作。')
            return False
        value = deepcopy(self.context())
        if value.get('unavailable') or not value.get('records'):
            self.status('请先选用当前已核验的 Word、Excel 成果。'); return False
        from .office_handoff import select_outputs
        select_outputs(value['records'])
        self.sources = [dict(id=f's{i+1}', **r) for i, r in enumerate(value['records'])]
        self.task = self.planning = None; self.view = {}; self.manifest = {'sources': self.sources}
        self._show()
        self.instruction.delete('1.0', 'end'); self.instruction.insert('1.0', value.get('instruction', ''))
        self.render(); return True

    def plan(self):
        instruction = self.instruction.get('1.0', 'end').strip()
        sources, pending = deepcopy(self.sources), self.planning
        parent_batch = self.parent_batch
        if not instruction or self.task: return False
        if not pending:
            self.submitted_workspace = deepcopy(self.workspace_context()) if self.workspace_context else None
        def operation():
            from .model import CloudClient
            BASE.mkdir(parents=True, exist_ok=True)
            root = pending
            if root:
                original = read_record(Path(root) / 'config.json')
                if original['instruction'] != instruction or original['sources'] != sources:
                    previous = planner.inspect(root)
                    if previous['state'] not in {'clarify', 'unsupported'}:
                        raise ValueError('office_planning_pending_draft_preserved')
                    root = None
            if root is None:
                created = planner.create(BASE, instruction, sources, parent_batch=parent_batch)
                root = created['root']
            self.messages.put(({'planning_root': str(root)}, None))
            return planner.plan(root, CloudClient(should_stop=self.stop.is_set))
        self.submitted_instruction = instruction
        self.submitted_ticket = self.instruction_draft.snapshot() if hasattr(self, 'instruction_draft') else None
        return self._launch(operation)

    def execute(self):
        if not self.task or self.view.get('state') not in {'review', 'ready', 'paused'}: return False
        task, sha, paused = self.task, self.view['manifest_sha256'], bool(self.pause.get())
        def operation():
            from .office_action_release import backend
            driver = self.backend_factory(task) if self.backend_factory is not None else backend(task)
            batch.approve(task, sha)
            return dict(batch.run(task, driver, stop=self.stop.is_set, pause_after_step=paused), batch_root=str(task))
        return self._launch(operation)

    def restore(self, path=None):
        if self.running or self.busy(): return False
        if self.task or self.planning or (self.dialog and self.dialog.winfo_exists() and self.instruction.get('1.0', 'end').strip()):
            self._show()
            self.status('当前任务与草稿已保留；重启后可从找回入口继续其他记录。')
            return False
        if path is None:
            from tkinter import filedialog
            path = filedialog.askdirectory(parent=self.root, initialdir=str(BASE), title='找回办公连续操作')
        if not path: return False
        self.submitted_instruction = self.submitted_workspace = self.submitted_ticket = None
        self._show()
        def operation():
            from .office_action_native import NativeBackend
            return dict(batch.inspect(path, NativeBackend(pilot=False)), batch_root=str(path))
        return self._launch(operation)

    def recover(self):
        if not self.task or self.view.get('state') != 'unknown': return False
        task, approved = self.task, self.view.get('manifest_sha256')
        def operation():
            from .office_action_native import NativeBackend
            created = batch.recover_preflight(task, NativeBackend(), Path(task).parent, approved)
            return {'state': 'review', 'batch_root': created['root'], 'manifest': created['manifest'],
                    'manifest_sha256': created['manifest_sha256'], 'next_index': 0,
                    'outputs': created['manifest']['sources']}
        return self._launch(operation)

    def recheck(self):
        if not self.task or self.view.get('state') != 'unknown': return False
        task, approved = self.task, self.view.get('manifest_sha256')
        def operation():
            from .office_action_native import NativeBackend
            created = batch.recover_saved(task, NativeBackend(), Path(task).parent, approved)
            return {'state': 'review', 'batch_root': created['root'], 'manifest': created['manifest'],
                    'manifest_sha256': created['manifest_sha256'], 'next_index': 0,
                    'outputs': created['manifest']['sources']}
        return self._launch(operation)

    def next_task(self):
        if self.view.get('state') != 'complete': return False
        # Re-authenticate final receipts before bringing the exact slots forward.
        task = self.task
        def operation():
            from .office_action_native import NativeBackend
            result = batch.inspect(task, NativeBackend(pilot=False))
            if result['state'] != 'complete': raise ValueError('batch_delivery_unverified')
            return {'next_sources': result['outputs'], 'parent_batch': str(task)}
        return self._launch(operation)

    def edit_task(self):
        task = self.task if self.view.get('state') == 'complete' else self.parent_batch if not self.task and not self.planning else None
        if not task or self.edit_apply is None or self.running or self.busy(): return False
        from .office_action_edit_handoff import prepare
        context = deepcopy(self.workspace_context())
        instruction = self.instruction.get('1.0', 'end-1c')
        submitted = self.submitted_instruction
        ticket = self.instruction_draft.snapshot()
        return self._launch(lambda: prepare(task, context, instruction, submitted, task_base=self.task_base,
                                            submitted_workspace=deepcopy(self.submitted_workspace), panel_ticket=ticket))

    def poll(self):
        if self.closed: return
        try:
            while True:
                result, error = self.messages.get_nowait()
                if result and set(result) == {'planning_root'}:
                    self.planning = result['planning_root']; continue
                self.running = False; self.on_busy(False)
                if error:
                    reason = {'office_action_filter_full_used_range_required': 'WPS 会扩大局部筛选范围，请审阅整个已用区域后再规划。',
                              'office_action_user_takeover': '检测到你正在操作电脑，自动步骤已停止。',
                              'office_action_unexpected_popup': '发现未确认的办公弹窗，自动步骤已停止。',
                              'office_action_release_changed': '此版本尚未完成新的测试和独立审查。',
                              'ActionError': '原生结果或格式保留核验未通过；文件和失败记录已保留，可尝试只读复核。'}.get(error, error)
                    self.label.set('已停止并保留记录：' + reason)
                    self.view = {**self.view, 'state': 'unknown'}
                elif 'edit_delivery' in result:
                    from .office_action_edit_handoff import adopt
                    accepted = adopt(result, self.workspace_context(), self.instruction.get('1.0', 'end-1c'), self.edit_apply,
                                     panel_ticket=self.instruction_draft.snapshot())
                    self.label.set('成果已接入主界面，可直接输入文字和单元格编辑要求。' if accepted else
                                   '草稿或来源已变化，未覆盖；成果记录保留，可重新接入。')
                    if accepted: self.dialog.withdraw()
                elif 'next_sources' in result:
                    self.sources = result['next_sources']
                    self.parent_batch = result['parent_batch']
                    self.task = self.planning = None; self.view = {}; self.manifest = {'sources': self.sources}
                    if (self.submitted_ticket is not None and hasattr(self, 'instruction_draft')
                            and self.instruction_draft.unchanged(self.submitted_ticket)):
                        self.instruction.delete('1.0', 'end')
                    self.label.set('最新成果已接入。请输入下一条办公操作指令，无需找文件。')
                else:
                    self.view = result
                    if result.get('batch_root'):
                        self.task = result['batch_root']; self.manifest = read_record(Path(self.task) / 'manifest.json')
                        self.sources = self.manifest['sources']
                    self.label.set(str(self.task or self.planning or ''))
                self.render()
        except queue.Empty: pass
        self.root.after(100, self.poll)

    def hide(self):
        if self.running: self.stop.set()
        if self.dialog: self.dialog.withdraw()

    def close(self):
        self.stop.set()
        if self.running: return False
        self.closed = True
        return True
