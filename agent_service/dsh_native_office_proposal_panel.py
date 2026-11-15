"""Optional cloud range suggestions; existing Office approval owns all effects."""
from copy import deepcopy
import json
import uuid
import tkinter as tk
from tkinter import ttk

from .office_input_review import location_label


class OfficeProposalControls:
    def __init__(self, owner):
        self.owner = owner
        self.reset()

    def reset(self):
        self.requested = False
        self.context = None
        self.bundle = None
        self.generation = None
        self.restart_record = None
        self.restart_instruction = None
        self.restore_pending = False
        self.restore_failed = False

    def state(self):
        """Persist a read-only record pointer, never file/window permission."""
        if not self.restart_record or not self.owner.current():
            return None
        p = self.owner.panel
        try:
            if self.context != (p.scope_controls.selection(), getattr(p, 'handoff', None)):
                return None
        except (ValueError, TypeError):
            return None
        source, inputs, kind = self.owner.binding()
        return {'schema': 1, 'record': self.restart_record,
                'instruction': self.restart_instruction or self.owner.ticket['text'],
                'source_run': str(source) if source else None,
                'inputs': [str(path) for path in inputs], 'source_kind': kind,
                'handoff_context': deepcopy(p.handoff['context']) if p.handoff else None}

    def load_state(self, state):
        """Stage an untrusted pointer; the worker must verify its original record."""
        if state is None:
            return
        p = self.owner.panel
        source, inputs, kind = self.owner.binding()
        if (type(state) is not dict or set(state) != {
                'schema', 'record', 'instruction', 'source_run', 'inputs', 'source_kind', 'handoff_context'}
                or state['schema'] != 1 or type(state['record']) is not str or not state['record']
                or type(state['instruction']) is not str or not state['instruction'].strip()
                or state['source_run'] != (str(source) if source else None)
                or state['inputs'] != [str(path) for path in inputs] or state['source_kind'] != kind):
            raise ValueError('native_office_proposal_state_invalid')
        self.owner.ticket, self.owner.anchor = p.draft.snapshot(), self.owner.binding()
        if state['handoff_context'] is not None:
            original = {'ticket': deepcopy(self.owner.ticket), 'source': self.owner.binding(),
                        'context': deepcopy(state['handoff_context'])}
            # A restarted main window may have a different revision or source.
            # Its old completion authority must never attach to a new draft.
            p.handoff = original if (state['instruction'] == self.owner.ticket['text']
                                     and p._handoff_current(original)) else None
        else:
            p.handoff = None
        self.capture()
        self.restart_record = state['record']
        self.restart_instruction = state['instruction']
        self.restore_pending = True

    def restore(self):
        """Reopen only the saved attempt, including a sealed answer child."""
        if not self.restart_record:
            self.restore_failed = True
            self.owner.panel.status.set('已有建议与当前任务无法核对；原记录保留，请明确选择手动范围。')
            return False
        from .dsh_native_office_proposal import recover_proposal
        generation, record = self.generation, self.restart_record
        self.restore_pending = False
        self.owner.panel.status.set('正在只读恢复原办公建议与问答；不调用模型，不继承编辑或窗口权限。')
        def work():
            recovered = recover_proposal(record)
            if recovered.get('recovery') == 'dispatched':
                return {'generation': generation,
                        'dispatched': self.owner.panel.store.inspect(recovered['task_id'])}
            return {'generation': generation, 'bundle': recovered}
        return self.owner.panel._work('office_proposal', work)

    def failed(self):
        self.close()
        self.owner.panel.office_scope = None
        self.restore_pending = False
        self.restore_failed = True

    def preserve_deferred_result(self):
        """Pause adoption without erasing the unchanged native task's attempt."""
        p = self.owner.panel
        if (p.closed or self.state() is None
                or self.owner.ticket['text'] != self.restart_instruction):
            return False
        handoff = getattr(p, 'handoff', None)
        deferred = (p.closing or p.stop_event.is_set() or p.pending_handoff
                    or handoff and not p._handoff_current(handoff))
        if not deferred:
            return False
        self.failed()
        p.status.set('原办公建议与问答指针保留；请先处理待选交接或重新打开只读核验，未采用结果或重复调用模型。')
        return True

    def retire_restart(self):
        """Clear the suggestion pointer after the native task ID is durable."""
        self.restart_record = None

    def capture(self):
        p = self.owner.panel
        self.requested = True
        self.generation = uuid.uuid4().hex
        self.context = deepcopy((p.scope_controls.selection(), getattr(p, 'handoff', None)))

    def current(self):
        p = self.owner.panel
        if (not self.requested or p.closed or p.closing or p.stop_event.is_set()
                or p.pending_handoff or not self.owner.current()):
            return False
        try:
            if self.context != (p.scope_controls.selection(), getattr(p, 'handoff', None)):
                return False
            handoff = getattr(p, 'handoff', None)
            return not handoff or p._handoff_current(handoff)
        except (ValueError, TypeError):
            return False

    def stale(self):
        if self.preserve_deferred_result():
            return
        self.owner.reset()
        self.owner.panel.status.set('草稿、来源或范围已变化；未采用建议，当前输入保留。')

    def start(self, catalog):
        p = self.owner.panel
        p.running = False
        p.on_busy(False)
        if not self.current():
            self.stale()
            p._controls()
            return False
        from .dsh_native_office_proposal import propose, reserve_proposal
        instruction = self.owner.ticket['text']
        generation = self.generation
        self.restart_record = reserve_proposal(p.store.base)
        self.restart_instruction = instruction
        if p.save() is False:
            return False
        record = self.restart_record
        p.status.set('正在云端建议本次文件和位置；建议需确认，尚未授权编辑。')
        return p._work('office_proposal', lambda: {'generation': generation,
            'bundle': propose(p.store.base, instruction, catalog, record=record, stop=p.stop_event.is_set)})

    def adopt_instruction(self, instruction):
        """Keep the main handoff context, updating only its native draft ticket."""
        p, owner = self.owner.panel, self.owner
        old = deepcopy(owner.ticket)
        ticket = p.draft.adopt(instruction)
        owner.ticket = ticket
        handoff = getattr(p, 'handoff', None)
        if handoff and handoff['ticket'] == old and handoff['source'] == owner.binding():
            handoff['ticket'] = deepcopy(ticket)
        self.context = deepcopy((p.scope_controls.selection(), getattr(p, 'handoff', None)))
        p.save()

    def show(self, result):
        if result['generation'] != self.generation:
            self.owner.panel.status.set('较早的范围建议未采用；当前输入保留。')
            return
        if (not self.current() or self.restart_instruction is not None
                and self.owner.ticket['text'] != self.restart_instruction):
            self.stale()
            return
        bundle = result['bundle']
        self.bundle = deepcopy(bundle)
        self.restart_record = bundle['record']
        self.restart_instruction = bundle['instruction']
        self.restore_failed = self.restore_pending = False
        self.adopt_instruction(bundle['instruction'])
        self._dialog()

    def reopen(self):
        if self.restore_failed or self.restore_pending or self.bundle is None:
            return self.restore()
        if not self.current():
            return False
        from .dsh_native_office_proposal import load_proposal
        generation, record = self.generation, self.bundle['record']
        self.owner.panel.status.set('正在只读核验已有建议；不重新读取目录或调用模型。')
        return self.owner.panel._work('office_proposal', lambda: {
            'generation': generation, 'bundle': load_proposal(record)})

    def close(self):
        dialog, self.owner.dialog = self.owner.dialog, None
        if dialog is not None and dialog.winfo_exists():
            dialog.destroy()

    def cancel(self):
        self.close()
        # Closing a reviewed suggestion revokes its scope, not its paid record.
        # A global reset or a changed context still invalidates this cache.
        self.owner.panel.office_scope = None
        if not self.current():
            if self.preserve_deferred_result():
                return
            self.owner.reset()
        self.owner.panel.status.set('建议未采用；原目录和问答记录保留。')

    def answer(self, answer):
        if not self.current():
            self.close()
            self.stale()
            return False
        if not answer.strip():
            self.owner.panel.status.set('请填写位置、范围或任务补充。')
            return False
        from .dsh_native_office_proposal import continue_proposal
        record = self.bundle['record']
        generation = self.generation
        self.close()
        p = self.owner.panel
        p.status.set('正在按补充建议范围；复用原核验目录，尚未授权编辑。')
        return p._work('office_proposal', lambda: {'generation': generation,
            'bundle': continue_proposal(record, answer, stop=p.stop_event.is_set)})

    def confirm(self):
        if not self.current():
            self.close()
            self.stale()
            return False
        bundle = deepcopy(self.bundle)
        if bundle['kind'] != 'selection':
            return False
        from .dsh_native_office_proposal import load_proposal
        from .dsh_native_office_panel import approve_selection
        from .office_scope import selection_from_indices
        def work():
            checked = load_proposal(bundle['record'])
            if checked != bundle:
                raise ValueError('native_office_proposal_changed')
            chosen = selection_from_indices(checked['catalog'], checked['indices'])
            return approve_selection(checked['instruction'], checked['catalog'], chosen)
        self.close()
        return self.owner.panel._work('office_scope', work)

    def manual(self):
        if not self.current():
            self.close()
            self.stale()
            return False
        self.close()
        self.owner.reset()
        return self.owner.choose()

    def _dialog(self):
        p, bundle = self.owner.panel, self.bundle
        win = tk.Toplevel(p.window)
        self.owner.dialog = win
        win.title('Jarvis · 本次办公范围建议')
        win.geometry('900x660')
        win.transient(p.window)
        ttk.Label(win, text='核对本次建议的文件、位置和原值；确认后仍须审阅实际修改差异。',
                  wraplength=860).pack(anchor='w', padx=12, pady=10)
        body = tk.Text(win, wrap='word', height=18)
        body.pack(fill='both', expand=True, padx=12)
        lines = ['任务：' + bundle['instruction']]
        if bundle['kind'] == 'selection':
            for fi, ei in bundle['indices']:
                file = bundle['catalog']['files'][fi]
                row = file['entries'][ei]
                lines.append(file['path'] + '\n' + location_label(row['at']) +
                             (' [只读，仅上下文]' if row['editable'] is not True else '') +
                             '\n原值：' + json.dumps(row['value'], ensure_ascii=False))
        else:
            lines.append(bundle['reason'])
        body.insert('1.0', '\n\n'.join(lines))
        body.configure(state='disabled')
        ttk.Label(win, text='补充或更正（保留原指令，继续同一建议记录）：').pack(anchor='w', padx=12, pady=(8, 0))
        answer = tk.Text(win, height=3, wrap='word')
        answer.pack(fill='x', padx=12, pady=5)
        row = ttk.Frame(win)
        row.pack(fill='x', padx=12, pady=12)
        if bundle['kind'] == 'selection':
            ttk.Button(row, text='确认本次文件与位置', command=self.confirm).pack(side='right')
        ttk.Button(row, text='提交补充（云端）', command=lambda: self.answer(answer.get('1.0', 'end-1c'))).pack(side='right', padx=6)
        ttk.Button(row, text='手动选择范围…', command=self.manual).pack(side='left')
        ttk.Button(row, text='取消', command=self.cancel).pack(side='left', padx=6)
        win.protocol('WM_DELETE_WINDOW', self.cancel)
        win.grab_set()
