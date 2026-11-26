"""Direct native DSH task UI; no planner, tool implementation or automatic replay."""
import json
from copy import deepcopy
import os
from pathlib import Path
import queue
import re
import threading
import tkinter as tk
from tkinter import filedialog, ttk
from uuid import uuid4

from .dsh_native_tasks import NativeTaskStore, inspect_native_outputs, inspect_partial_outputs
from .instruction_draft import InstructionDraft
from .dsh_native_scope_panel import NativeScopeControls
from .dsh_native_office_panel import NativeOfficeControls
from .dsh_native_agent_desktop_panel import NativeAgentDesktopControls, scope_summary
from .workspace_state import _safe_components


LABELS = {
    'prepared': '已准备，尚未执行', 'running': '运行中',
    'execution_completed': '执行结束，成果已核验',
    'failed': '执行或核验失败，原记录保留',
    'validation_failed': '成果核验失败，未交给下一任务',
    'interrupted': '任务中断，未自动重做',
    'unknown': '作用未明，禁止自动重做',
    'paused': '已在模型边界暂停，原记录和已完成动作保留',
}


class NativeDSHPanel:
    def __init__(self, root, *, store=None, busy=lambda: False, on_busy=lambda value: None,
                 on_submitted=lambda ticket, context: None,
                 on_completed=lambda ticket, record, context: None,
                 on_source_changed=lambda summary: None,
                 handoff_is_current=lambda context: True):
        self.store = store or NativeTaskStore()
        self.busy, self.on_busy = busy, on_busy
        self.on_submitted, self.on_completed = on_submitted, on_completed
        self.on_source_changed = on_source_changed
        self.handoff_is_current = handoff_is_current
        self.handoff = self.pending_handoff = None
        self.deferred_handoff = None
        self.handoff_refresh_id = None
        self.restore_inspection = False
        self.source_artifacts = []
        self.office_scope = None
        self.office_proposal_inflight = None
        self.handoff_backup = ''
        self.running = self.closed = self.closing = False
        self.messages, self.stop_event = queue.Queue(), threading.Event()
        self.source_run, self.inputs, self.current_id = None, [], None
        self.source_kind = 'completed'
        self.save_error = False
        self.window = tk.Toplevel(root)
        self.window.title('Jarvis · DSH 任务')
        self.window.geometry('800x820')
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='描述任务后直接交给 DSH。成果可连续使用，旧任务和原文件保留。',
                  wraplength=750).pack(anchor='w')
        ttk.Label(frame, text='可处理文件，并在选定范围内读取公开网页、操作资源管理器、WPS 和受限计算器算术。'
                  '所选内容会提供给已授权的云模型。', wraplength=750).pack(anchor='w', pady=5)
        self.text = tk.Text(frame, height=7, wrap='word')
        self.text.pack(fill='both', expand=True)
        self.draft = InstructionDraft(self.text)
        self.handoff_frame = ttk.LabelFrame(frame, text='主界面任务交接', padding=6)
        self.handoff_preview = tk.Text(self.handoff_frame, height=4, wrap='word', state='disabled')
        self.handoff_preview.pack(fill='x')
        self.adopt_button = ttk.Button(self.handoff_frame, text='使用主界面任务', command=self.adopt_handoff)
        self.adopt_button.pack(side='left')
        self.retain_button = ttk.Button(self.handoff_frame, text='保留 DSH 草稿', command=self.retain_handoff)
        self.retain_button.pack(side='left', padx=5)
        self.source_label = tk.StringVar(value='未带入文件。可添加本地资料，或接入已有 DSH 任务的成果。')
        self.source_label_widget = ttk.Label(frame, textvariable=self.source_label, wraplength=750)
        self.source_label_widget.pack(anchor='w', pady=6)
        row = ttk.Frame(frame)
        row.pack(fill='x')
        self.input_button = ttk.Button(row, text='添加本地资料…', command=self.choose_inputs)
        self.input_button.pack(side='left')
        self.import_button = ttk.Button(row, text='接入已有 DSH 任务…', command=self.choose_source)
        self.import_button.pack(side='left', padx=5)
        self.clear_button = ttk.Button(row, text='不带入成果', command=self.clear_source)
        self.clear_button.pack(side='left')
        self.scope_controls = NativeScopeControls(frame, draft=self.draft, refresh=self.refresh_windows)
        self.unified_mode = tk.BooleanVar(value=False)
        self.unified_option = ttk.Checkbutton(frame, variable=self.unified_mode,
            text='本次允许 DSH 连续调用办公编辑与所选资源管理器（编辑仍逐批确认）')
        self.unified_option.pack(anchor='w')
        self.office_controls = NativeOfficeControls(self, frame)
        self.agent_desktop_controls = NativeAgentDesktopControls(self, frame)
        row = ttk.Frame(frame)
        row.pack(fill='x', pady=9)
        self.start_button = ttk.Button(row, text='开始 DSH 任务', command=self.start)
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(row, text='停止任务', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=6)
        self.carry_button = ttk.Button(row, text='成果接到下一任务', command=self.carry, state='disabled')
        self.carry_button.pack(side='left')
        self.partial_button = ttk.Button(row, text='采用失败任务核验文件', command=self.carry_partial, state='disabled')
        self.partial_button.pack(side='left', padx=6)
        self.capture_button = ttk.Button(row, text='复用已核捕获', command=self.carry_capture, state='disabled')
        self.capture_button.pack(side='left')
        self.status = tk.StringVar(value='等待任务。打开此窗口不会调用模型或重复派发。')
        ttk.Label(frame, textvariable=self.status, wraplength=750).pack(anchor='w')
        self.history = ttk.Combobox(frame, state='readonly')
        self.history.pack(fill='x', pady=8)
        self.history.bind('<<ComboboxSelected>>', self.select_history)
        self.detail = tk.Text(frame, height=10, wrap='word', state='disabled')
        self.detail.pack(fill='both', expand=True)
        self.record = None
        self.state_path = Path(self.store.base) / 'ui-state.json'
        self.state_bytes = None
        self._load()
        self.refresh_history()
        self.poll_id = self.window.after(150, self.poll)
        self.save_id = self.window.after(600, self.autosave)
        if self.office_controls.proposals.restore_pending and not self.save_error:
            self.office_controls.proposals.restore()
            self.restore_inspection = self.running
        elif self.source_kind == 'verified_capture' and self.source_run:
            from .dsh_native_capture_source import inspect_capture_bundle
            source = self.source_run
            self._work('capture-source-restore', lambda: (str(source), inspect_capture_bundle(source)['artifacts']))
            self.restore_inspection = self.running
        elif self.current_id:
            self.inspect_current()
            self.restore_inspection = self.running

    def _controls(self):
        ready = not self.running and not self.closing and not self.save_error
        for button in (self.start_button, self.input_button, self.import_button, self.clear_button):
            button.configure(state='normal' if ready else 'disabled')
        self.stop_button.configure(state='normal' if self.running else 'disabled')
        self.carry_button.configure(state='normal' if ready and self.record and self.record.get('artifacts')
                                    and self.record.get('status') == 'execution_completed' else 'disabled')
        self.partial_button.configure(state='normal' if ready and self.record and self.record.get('partial_verified')
                                      and self.record.get('status') == 'failed' else 'disabled')
        self.capture_button.configure(state='normal' if ready and self.record and self.record.get('agent_desktop_scope')
                                      and self.record.get('status') in {'failed', 'paused', 'execution_completed'} else 'disabled')
        self.history.configure(state='readonly' if ready else 'disabled')
        self.scope_controls.controls(ready)
        if hasattr(self, 'unified_option'):
            self.unified_option.configure(state='normal' if ready else 'disabled')
        self.office_controls.button.configure(state='normal' if ready else 'disabled')
        self.office_controls.proposal_button.configure(state='normal' if ready else 'disabled',
            text=('查看原范围建议（只读）' if self.office_controls.proposals.state() is not None
                  else '按指令建议范围（云端）'))
        self.agent_desktop_controls.controls(ready)
        for button in (self.adopt_button, self.retain_button):
            button.configure(state='normal' if ready and self.pending_handoff else 'disabled')

    def _load(self):
        try:
            _safe_components(self.state_path.absolute())
            if self.state_path.exists():
                self.state_bytes = self.state_path.read_bytes()
                if len(self.state_bytes) > 100000:
                    raise ValueError('state_too_large')
                state = json.loads(self.state_bytes)
                if state.get('schema') != 1 or not isinstance(state.get('draft'), str):
                    raise ValueError('state_invalid')
                self.draft.adopt(state['draft'])
                self.source_run = Path(state['source_run']) if state.get('source_run') else None
                self.source_kind = state.get('source_kind', 'completed')
                if self.source_kind not in {'completed', 'verified_partial', 'verified_capture'} or (not self.source_run and self.source_kind != 'completed'):
                    raise ValueError('state_invalid')
                self.inputs = [Path(p) for p in state.get('inputs', [])]
                self.current_id = state.get('current_id')
                self.handoff_backup = state.get('handoff_backup', '')
                if not isinstance(self.handoff_backup, str):
                    raise ValueError('state_invalid')
                if self.handoff_backup:
                    self._handoff_preview('上次明确替换前的 DSH 草稿（可复制）：\n' + self.handoff_backup)
                self.office_controls.proposals.load_state(state.get('office_proposal'))
                self._source_text()
        except Exception:
            self.save_error = True
            self.status.set('界面记录无法核对；已保留原文件，不会执行或覆盖。')
        self._controls()

    def save(self):
        if self.save_error:
            return False
        data = self._encode_state(self._state_payload())
        if len(data) > 100000:
            self.status.set('草稿与保留历史超过界面记录容量；原文件未覆盖，请先保留当前内容。')
            return False
        try:
            _safe_components(self.state_path.absolute())
            current = self.state_path.read_bytes() if self.state_path.exists() else None
            if current != self.state_bytes:
                raise ValueError('ui_state_changed_in_another_window')
            if data != current:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.state_path.with_name('ui-state-' + uuid4().hex + '.new')
                with temp.open('xb') as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self.state_path)
                self.state_bytes = data
            return True
        except Exception:
            self.save_error = True
            self.status.set('草稿保存冲突或失败；已停止新任务提交，请保留当前草稿后重新打开。')
            self._controls()
            return False

    def _state_payload(self):
        state = {'schema': 1, 'draft': self.draft.snapshot()['text'],
                'source_run': str(self.source_run) if self.source_run else None,
                'source_kind': self.source_kind,
                'inputs': [str(p) for p in self.inputs], 'current_id': self.current_id,
                'handoff_backup': self.handoff_backup}
        proposal = self.office_proposal_inflight or self.office_controls.proposals.state()
        if proposal is not None:
            state['office_proposal'] = proposal
        return state

    @staticmethod
    def _encode_state(payload):
        return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')

    def autosave(self):
        if not self.closed:
            self.save()
            self.save_id = self.window.after(600, self.autosave)

    def _handoff_preview(self, text):
        self.handoff_frame.pack(fill='x', pady=5, before=self.source_label_widget)
        self.handoff_preview.configure(state='normal')
        self.handoff_preview.replace('1.0', 'end', text)
        self.handoff_preview.configure(state='disabled')

    def offer_handoff(self, text, *, input_paths=None, context=None):
        """Stage a main-window draft; never execute or inherit its permission scope.

        None inputs keep the existing native source; an explicit list replaces it.
        The caller verifies input eligibility before offering paths. Preparation
        still performs the native store's byte verification before execution.
        """
        if self.closed or self.closing or self.save_error:
            return 'blocked'
        if not isinstance(text, str) or not text.strip():
            return 'blocked'
        incoming = {'text': text, 'inputs': None if input_paths is None else [Path(p) for p in input_paths],
                    'context': deepcopy(context)}
        if not self._handoff_current(incoming):
            return 'blocked'
        if self.running and self.restore_inspection and self.deferred_handoff is None:
            self.deferred_handoff = incoming
            return 'queued'
        if self.running or self.busy():
            return 'busy'
        current = self.draft.snapshot()['text']
        suggestion = self.office_controls.proposals.state()
        if (suggestion is not None and self.handoff is not None
                and incoming['context'] == self.handoff['context']
                and text == current and (incoming['inputs'] is None or
                    (self.source_run is None and self.inputs == incoming['inputs']))):
            return 'adopted'  # The same handoff must not discard its paid suggestion.
        self.pending_handoff = incoming
        self.agent_desktop_controls.reset()
        source_conflict = (incoming['inputs'] is not None and
                           (self.source_run is not None or self.inputs != incoming['inputs']))
        if (suggestion is not None or (current.strip() and current != text)
                or (source_conflict and (self.source_run or self.inputs))):
            paths = '、'.join(str(p) for p in incoming['inputs'] or []) or '无'
            self._handoff_preview('主界面传入的任务（尚未采用）：\n' + text +
                                  '\n传入资料：' + (paths if incoming['inputs'] is not None else '保留当前 DSH 来源'))
            self.status.set('DSH 中已有不同草稿或来源；请选择采用主界面任务及其资料，或保留当前内容。不会自动执行。')
            self._controls()
            return 'conflict'
        return 'adopted' if self.adopt_handoff() else 'blocked'

    def adopt_handoff(self):
        if self.running or self.busy() or self.save_error or not self.pending_handoff:
            return False
        incoming = self.pending_handoff
        if not self._handoff_current(incoming):
            self.pending_handoff = None
            self._controls()
            return False
        current = self.draft.snapshot()['text']
        backup = self.handoff_backup
        if current.strip() and current != incoming['text']:
            backup += ('\n\n' if backup else '') + current
        candidate = self._state_payload()
        candidate.update(draft=incoming['text'], handoff_backup=backup)
        if incoming['inputs'] is not None:
            candidate.update(inputs=[str(p) for p in incoming['inputs']], source_run=None, source_kind='completed')
        if len(self._encode_state(candidate)) > 100000:
            self.status.set('交接后草稿与保留历史将超过记录容量；未采用，当前草稿、来源和历史均保留。')
            return False
        self.handoff_backup = backup
        ticket = self.draft.adopt(incoming['text'])
        if incoming['inputs'] is not None:
            self.inputs, self.source_run = incoming['inputs'], None
            self.source_kind = 'completed'
            self.source_artifacts = []
        self.handoff = {'ticket': ticket, 'context': incoming['context'],
                        'source': (self.source_run, tuple(self.inputs), self.source_kind)}
        self.pending_handoff = None
        # New main handoffs are task drafts, never approval for the old scope.
        self.scope_controls.sites.set('')
        self.scope_controls.web_interaction.set(False)
        self.scope_controls.set_windows([])
        self.office_controls.reset()
        self.agent_desktop_controls.reset()
        self._source_text()
        if self.handoff_backup:
            self._handoff_preview('明确替换前的 DSH 草稿（可复制）：\n' + self.handoff_backup)
        else:
            self.handoff_frame.pack_forget()
        self.status.set('主界面任务已带入；请核对资料和本次范围，再点击开始 DSH 任务。')
        self._controls()
        saved = self.save()
        if saved:
            if self.handoff_refresh_id is not None:
                self.window.after_cancel(self.handoff_refresh_id)
            binding = (self.source_run, tuple(self.inputs), self.source_kind)
            self.handoff_refresh_id = self.window.after_idle(
                lambda: self._refresh_handoff_windows(ticket, binding))
        return saved

    def _handoff_windows_current(self, ticket, binding):
        return (not self.closed and not self.closing and not self.pending_handoff
                and self.handoff is not None and self.handoff['ticket'] == ticket
                and self.draft.unchanged(ticket)
                and binding == (self.source_run, tuple(self.inputs), self.source_kind)
                and self._handoff_current(self.handoff))

    def _refresh_handoff_windows(self, ticket, binding):
        self.handoff_refresh_id = None
        if (self.running or self.busy() or self.save_error
                or not self._handoff_windows_current(ticket, binding)):
            return False
        from .dsh_native_scope import discover_windows
        self.status.set('正在只读识别本次候选窗口；请稍候选择，不会点击或输入。')
        return self._work('handoff-windows', lambda: (ticket, binding,
            discover_windows(stop=self.stop_event.is_set)))

    def _handoff_current(self, incoming):
        try:
            current = self.handoff_is_current(deepcopy(incoming['context']))
        except Exception:
            current = False
        if not current:
            self.status.set('主界面任务或来源已改变；本次交接已取消，请从主界面重新提交。')
        return bool(current)

    def retain_handoff(self):
        if self.running or self.busy() or not self.pending_handoff:
            return False
        suggestion = self.office_controls.proposals.state()
        self.pending_handoff = None
        self.handoff = None
        if suggestion is not None:
            self.office_controls.proposals.context = deepcopy((self.scope_controls.selection(), None))
        if self.handoff_backup:
            self._handoff_preview('明确替换前的 DSH 草稿（可复制）：\n' + self.handoff_backup)
        else:
            self.handoff_frame.pack_forget()
        self.status.set('已保留 DSH 草稿；主界面任务未提交。')
        self._controls()
        return True

    def _source_text(self):
        if self.source_run:
            name = self.source_run.parent.name[:10] if self.source_run.name == 'run' else self.source_run.name
            if self.record and Path(self.record.get('run_root', '')) == self.source_run:
                artifacts = (self.record.get('partial_artifacts', []) if self.source_kind == 'verified_partial'
                             and self.record.get('partial_verified') else self.record.get('artifacts', []))
                name = '、'.join(Path(a['path']).name for a in artifacts) or name
                self.source_artifacts = deepcopy(artifacts)
            elif (self.record and self.record.get('status') == 'execution_completed'
                    and self.record.get('source_run')
                    and Path(self.record['source_run']) == self.source_run
                    and self.record.get('source_kind', 'completed') == self.source_kind):
                # A read-only child may produce no new files. Keep the exact
                # inspected input lineage visible, never reclassify its parent.
                artifacts = self.record.get('source_artifacts', [])
                name = '、'.join(Path(a['path']).name for a in artifacts) or name
                self.source_artifacts = deepcopy(artifacts)
            prefix = (('已核验历史捕获，原任务状态保留：' if self.source_artifacts else '历史捕获待核验，尚不可交付：') if self.source_kind == 'verified_capture' else
                      '失败任务中的已核验文件，原失败保留：' if self.source_kind == 'verified_partial' else '下一任务将使用已核验成果：')
            self.source_label.set(prefix + name + '（提交时再次核验并复制）')
        else:
            self.source_label.set('本地资料：' + ('、'.join(p.name for p in self.inputs) or '无'))
        self._notify(self.on_source_changed, {'source_run': str(self.source_run) if self.source_run else None,
            'input_paths': [str(p) for p in self.inputs], 'artifacts': deepcopy(self.source_artifacts),
            'source_kind': self.source_kind,
            'verified': bool(self.source_run and self.source_artifacts)})

    def _notify(self, callback, *args):
        try:
            callback(*args)
        except Exception:
            self.status.set('主界面状态更新失败；任务与草稿仍在 DSH 窗口保留，不会自动重试。')

    def choose_inputs(self):
        if self.running or self.busy():
            return
        paths = filedialog.askopenfilenames(parent=self.window, title='选择允许交给云模型的资料')
        if paths:
            self.office_controls.reset()
            self.agent_desktop_controls.reset()
            self.inputs, self.source_run = [Path(p) for p in paths], None
            self.source_kind = 'completed'
            self.source_artifacts = []
            self._source_text()
            self.save()

    def choose_source(self):
        if self.running or self.busy():
            return
        path = filedialog.askdirectory(parent=self.window, title='选择已有 DSH 任务记录目录')
        if path:
            source = Path(path)
            self._work('source', lambda: (str(source), inspect_native_outputs(source)))

    def clear_source(self):
        if self.running:
            return
        self.source_run, self.inputs = None, []
        self.source_kind = 'completed'
        self.source_artifacts = []
        self.office_controls.reset()
        self.agent_desktop_controls.reset()
        self._source_text()
        self.save()

    def _work(self, kind, work):
        if self.closed or self.running or self.save_error or self.busy():
            return False
        self.running = True
        self.agent_desktop_controls.prepared({})
        self.stop_event = threading.Event()
        self.on_busy(True)
        self._controls()
        def worker():
            try:
                self.messages.put((kind, work(), None))
            except Exception as exc:
                code = str(exc)
                detail = code if re.fullmatch(r'[a-z][a-z0-9_]{1,100}', code) else type(exc).__name__
                self.messages.put((kind, None, '任务未完成（' + detail + '）；原记录保留，未自动重试。'))
        try:
            threading.Thread(target=worker, daemon=True, name='jarvis-native-dsh-ui').start()
        except Exception:
            self.running = False
            self.on_busy(False)
            self._controls()
            self.status.set('无法启动任务线程；未执行。')
            return False
        return True

    def unified_enabled(self):
        option = getattr(self, 'unified_mode', None)
        return option is not None and option.get() is True

    def start(self):
        if self.running or self.busy() or not self.save():
            return False
        if self.pending_handoff:
            self.status.set('请先选择使用主界面任务或保留 DSH 草稿。')
            return False
        if (self.office_proposal_inflight is not None or self.office_scope is None
                and self.office_controls.proposals.state() is not None):
            self.status.set('请先核对并确认原办公建议，或明确选择手动范围；未重复调用模型。')
            return False
        ticket = self.draft.snapshot()
        if not ticket['text'].strip():
            self.status.set('请先输入要做的任务。')
            return False
        source, inputs, source_kind = self.source_run, list(self.inputs), self.source_kind
        try:
            choice = self.scope_controls.selection()
        except ValueError as exc:
            self.status.set('公开搜索请先选择网站，且不要同时选择窗口。' if str(exc) == 'native_web_requires_sites_only'
                            else '本次最多选择两个窗口；请缩小范围。')
            return False
        office_scope = deepcopy(self.office_scope)
        try:
            agent_desktop_choice = self.agent_desktop_controls.selection()
        except ValueError:
            self.status.set('草稿或来源已改变；请重新选择 agent-desktop 的本次范围。')
            return False
        if agent_desktop_choice and (choice['sites'] or choice['windows'] or choice.get('web_interaction') or office_scope is not None):
            self.status.set('agent-desktop 暂不能与旧网页、窗口或办公范围混用；请先明确清空其它范围。')
            return False
        if office_scope is not None:
            if not self.office_controls.current():
                self.office_controls.reset()
                self.status.set('草稿或来源已改变；请重新选择本次办公文件和范围。')
                return False
            if choice['sites'] or (choice['windows'] and not self.unified_enabled()):
                self.status.set('本次办公范围暂不能与网页或窗口范围混用；请清空网页和窗口选择后继续。')
                return False
        unified = bool(office_scope is not None and choice['windows'] and self.unified_enabled())
        self.ticket = ticket
        self.submission_context = (deepcopy(self.handoff['context']) if self.handoff
                                   and self.draft.unchanged(self.handoff['ticket'])
                                   and self.handoff['source'] == (self.source_run, tuple(self.inputs), self.source_kind) else None)
        proposal_pointer = self.office_controls.proposals.state() if office_scope is not None else None
        def work():
            source_options = {'source_kind': source_kind} if source_kind != 'completed' else {}
            if agent_desktop_choice:
                scope = self.agent_desktop_controls.scope_factory(ticket['text'], agent_desktop_choice['windows'],
                            document_paths=agent_desktop_choice['document_paths'],
                            **{key: agent_desktop_choice[key] for key in ('observation_profile', 'execution_mode') if key in agent_desktop_choice})
                record = self.store.prepare(ticket['text'], source_run=source, input_paths=inputs,
                                            agent_desktop_scope=scope, **source_options)
            elif office_scope is not None:
                if unified:
                    from .dsh_native_scope import prepare_scope
                    from .dsh_native_unified import prepare_unified
                    binding = prepare_unified(ticket['text'], office_scope, prepare_scope(ticket['text'], **choice))
                    record = self.store.prepare(ticket['text'], source_run=source, input_paths=inputs,
                                                unified_scope=binding, **source_options)
                else:
                    record = self.store.prepare(ticket['text'], source_run=source, input_paths=inputs,
                                                office_scope=office_scope, **source_options)
            elif choice['sites'] or choice['windows']:
                from .dsh_native_scope import prepare_scope
                scope = prepare_scope(ticket['text'], **choice)
                record = self.store.prepare(ticket['text'], source_run=source, input_paths=inputs, scope=scope, **source_options)
            else:
                record = self.store.prepare(ticket['text'], source_run=source, input_paths=inputs, **source_options)
            if proposal_pointer is not None:
                from .dsh_native_office_proposal import mark_proposal_dispatched
                mark_proposal_dispatched(proposal_pointer['record'], record)
            self.messages.put(('prepared', record, None))
            if office_scope is not None:
                return self.store.execute(record['id'], stop_event=self.stop_event, review=self._request_review)
            return self.store.execute(record['id'], stop_event=self.stop_event)
        self.status.set('DSH 正在执行；可继续写下一条草稿。已完成步骤不会因刷新而重做。')
        self.office_proposal_inflight = deepcopy(proposal_pointer)
        if not self.save():
            self.office_proposal_inflight = None
            return False
        started = self._work('execute', work)
        if started:
            self.scope_controls.submitted(choice)
            if hasattr(self, 'unified_mode'):
                self.unified_mode.set(False)
            self.office_controls.reset()
            self.agent_desktop_controls.reset()
            # Keep the exact main-draft link until a task was really prepared.
            # A zero-dispatch preparation failure must not orphan its retry.
            self._notify(self.on_submitted, deepcopy(ticket), deepcopy(self.submission_context))
        return started

    def _request_review(self, plan):
        return self.office_controls.request_review(plan)

    def refresh_windows(self):
        from .dsh_native_scope import discover_windows
        self.status.set('正在只读识别可操作窗口；不会点击或输入。')
        self._work('windows', lambda: discover_windows(stop=self.stop_event.is_set))

    def stop(self):
        if self.running:
            self.stop_event.set()
            self.office_controls.cancel()
            self.agent_desktop_controls.close()
            self.status.set('正在停止；未决调用和未知作用保留，不自动重试。')

    def refresh_history(self):
        try:
            self.records = self.store.list_tasks()
            self.history.configure(values=[r['id'] + ' · ' + LABELS.get(r['status'], r['status'])
                                           for r in self.records])
            for i, record in enumerate(self.records):
                if record['id'] == self.current_id:
                    self.history.current(i)
                    break
        except Exception:
            self.records = []
            self.status.set('任务列表暂不可读；旧记录保留。')

    def select_history(self, _event=None):
        i = self.history.current()
        if i >= 0 and not self.running:
            self.current_id = self.records[i]['id']
            self.save()
            self.inspect_current()

    def inspect_current(self):
        task_id = self.current_id
        if task_id:
            def inspect():
                from .dsh_csv_edit_summary import history_summary

                record = self.store.inspect(task_id)
                return record, history_summary(self.store, record)
            self._work('inspect', inspect)

    def _show(self, record, csv_edit_summary=None):
        self.record = record
        self.current_id = record['id']
        label = LABELS.get(record['status'], record['status'])
        self.status.set(label + '。退出码不等于目标完全达成，请核对成果。')
        lines = [record.get('task', ''), label]
        scope = record.get('capability_scope')
        if scope:
            sites = '、'.join(scope.get('browser_hosts', [])) or '无'
            windows = '、'.join(w.get('title', '未命名窗口') for w in scope.get('windows', [])) or '无'
            lines.append('此任务已批准范围：公开网站 ' + sites + '；Windows 窗口 ' + windows)
            if scope.get('web_interaction'):
                lines.append('此任务允许公开站内搜索及安全结果链接；新任务需重新选择。')
        if record.get('agent_desktop_scope'):
            lines.append('此任务 agent-desktop 原批准范围（仅此任务，不继承到新草稿）：\n'
                         + scope_summary(record['agent_desktop_scope']))
        if record.get('message'):
            lines.append(str(record['message']))
        if csv_edit_summary:
            lines.append(csv_edit_summary)
        self.scope_controls.applied.set('上方范围只用于下一次提交；历史任务的已批准范围显示在结果区。')
        if record.get('final_text'):
            lines.append('DSH 回复（请核对结果与未完成部分）：\n' + str(record['final_text']))
        if record.get('parent_failure_preserved'):
            lines.append('原任务失败记录保留；本次为独立的只读续接，不代表未完成的操作已经执行。')
        if record.get('error'):
            lines.append('原因：' + str(record['error']))
        for artifact in record.get('artifacts', []):
            lines.append(str(artifact['path']) + '\nSHA-256: ' + artifact['sha256'])
        if record.get('status') == 'failed' and record.get('partial_verified'):
            lines.append('原任务仍失败。以下文件及回执已只读核验；可点击“采用失败任务核验文件”带入独立新任务，旧任务不重做。')
            for artifact in record.get('partial_artifacts', []):
                lines.append(str(artifact['path']) + '\nSHA-256: ' + artifact['sha256'])
        metrics = record.get('metrics')
        if metrics:
            lines.append('本次用量：' + json.dumps(metrics, ensure_ascii=False))
        self.detail.configure(state='normal')
        self.detail.replace('1.0', 'end', '\n\n'.join(lines))
        self.detail.configure(state='disabled')
        self._source_text()

    def carry(self):
        if (self.running or not self.record or self.record.get('status') != 'execution_completed'
                or not self.record.get('artifacts')):
            return False
        self.source_run, self.inputs = Path(self.record['run_root']), []
        self.source_kind = 'completed'
        self.office_controls.reset()
        self.agent_desktop_controls.reset()
        self._source_text()
        self.save()
        return True

    def carry_partial(self):
        if (self.running or not self.record or self.record.get('status') != 'failed'
                or not self.record.get('partial_verified')):
            return False
        source = Path(self.record['run_root'])
        return self._work('partial-source', lambda: (str(source), inspect_partial_outputs(source)))

    def carry_capture(self):
        if (self.running or self.busy() or not self.record or not self.record.get('agent_desktop_scope')
                or self.record.get('status') not in {'failed', 'paused', 'execution_completed'}):
            return False
        from .dsh_native_capture_source import prepare_capture_source
        source = Path(self.record['run_root'])
        runs = [source]
        parent = self.record.get('agent_desktop_resume', {}).get('source')
        if parent:
            runs.insert(0, Path(parent))
        target = Path(self.store.base).parent / 'dsh-captures' / uuid4().hex
        def work():
            proof = prepare_capture_source(runs, target)
            return proof['bundle_path'], proof['artifacts']
        return self._work('capture-source', work)

    def poll(self):
        if self.closed:
            return
        self.office_controls.poll()
        try:
            while True:
                kind, result, error = self.messages.get_nowait()
                if kind == 'prepared':
                    self.handoff = None
                    self.current_id = result['id']
                    self.office_proposal_inflight = None
                    self.office_controls.proposals.retire_restart()
                    self.agent_desktop_controls.prepared(result)
                    self.save()
                    self._controls()
                    continue
                if kind == 'office_review':
                    try:
                        self.office_controls.show_review(result)
                    except Exception:
                        result.finish(None)
                        self.stop_event.set()
                        self.office_controls.dismiss_review()
                        self.status.set('编辑差异无法显示；未批准修改，DSH 正在停止。')
                    continue
                if kind == 'office_catalog' and not error:
                    try:
                        self.office_controls.show_catalog(result)
                    except Exception:
                        self.stop_event.set()
                        self.office_controls.cancel()
                        self.office_controls.reset()
                        self.running = False
                        self.on_busy(False)
                        self._controls()
                        self.status.set('办公范围无法显示；尚未调用模型。')
                    continue
                self.running = False
                self.agent_desktop_controls.prepared({})
                self.on_busy(False)
                if error:
                    self.status.set(error)
                    if kind == 'execute' and self.office_proposal_inflight is not None:
                        self.office_controls.proposals.load_state(self.office_proposal_inflight)
                        self.office_controls.proposals.failed()
                        self.office_proposal_inflight = None
                    if kind == 'agent-desktop-windows':
                        self.agent_desktop_controls.clear_selection()
                    if (kind == 'office_proposal' or kind == 'office_scope'
                            and self.office_controls.proposals.restart_record is not None):
                        self.office_controls.proposals.failed()
                    elif kind in {'office_catalog', 'office_scope'}:
                        self.office_controls.reset()
                elif kind == 'office_proposal':
                    try:
                        if 'dispatched' in result:
                            if result['generation'] == self.office_controls.proposals.generation:
                                self.office_controls.proposals.close()
                                self.office_controls.reset()
                                self.handoff = None
                                self.current_id = result['dispatched']['id']
                                self._show(result['dispatched'])
                                self.status.set('已只读恢复原任务记录；未重新建议、执行或重放旧动作。')
                        else:
                            self.office_controls.proposals.show(result)
                    except Exception:
                        self.office_controls.proposals.failed()
                        self.status.set('范围建议无法显示；原记录保留，未授权编辑。')
                elif kind == 'office_scope':
                    self.office_controls.accept(result)
                elif kind in {'source', 'partial-source', 'capture-source', 'capture-source-restore'}:
                    self.office_controls.reset()
                    self.agent_desktop_controls.reset()
                    self.source_run, self.inputs = Path(result[0]), []
                    self.source_kind = ('verified_capture' if kind in {'capture-source', 'capture-source-restore'} else
                                        'verified_partial' if kind == 'partial-source' else 'completed')
                    self.source_artifacts = deepcopy(result[1])
                    self._source_text()
                    if kind in {'partial-source', 'capture-source', 'capture-source-restore'}:
                        self.scope_controls.sites.set('')
                        self.scope_controls.web_interaction.set(False)
                        self.scope_controls.set_windows([])
                        self.status.set('已接入只读核验资料；原失败和未完成部分保留。请审阅新指令并开始独立任务，不重做原操作。')
                    else:
                        self.status.set('来源成果已核验；输入下一任务即可。')
                elif kind == 'windows':
                    self.scope_controls.set_windows(result)
                    self.status.set('窗口已刷新；选定范围后输入任务并开始。')
                elif kind == 'handoff-windows':
                    ticket, binding, windows = result
                    if (not self.stop_event.is_set()
                            and self._handoff_windows_current(ticket, binding)):
                        self.scope_controls.set_windows(windows)
                        self.status.set('主界面任务已带入，候选窗口已刷新；请核对来源并选择本次范围。')
                elif kind == 'agent-desktop-windows':
                    self.agent_desktop_controls.show_windows(result)
                elif kind == 'inspect':
                    self._show(*result)
                else:
                    self._show(result)
                    if kind == 'execute' and result.get('status') == 'execution_completed':
                        self.draft.complete(self.ticket)
                        self.carry()
                        self._notify(self.on_completed, deepcopy(self.ticket), deepcopy(result),
                                     deepcopy(self.submission_context))
                    elif kind == 'agent-desktop-resume' and result.get('status') == 'execution_completed':
                        # A resume owns the historical task, never the current
                        # draft ticket. Reuse the ordinary verified-source path.
                        self.carry()
                if self.restore_inspection:
                    self.restore_inspection = False
                    incoming, self.deferred_handoff = self.deferred_handoff, None
                    if incoming is not None:
                        self.offer_handoff(incoming['text'], input_paths=incoming['inputs'],
                                           context=incoming['context'])
                self.refresh_history()
                self.save()
                self._controls()
        except queue.Empty:
            pass
        if self.closing and not self.running:
            self.close()
        else:
            self.poll_id = self.window.after(150, self.poll)

    def close(self):
        if self.closed:
            return
        if self.running:
            self.closing = True
            self.stop()
            self._controls()
            return
        if not self.save():
            self.closing = False
            return
        self.closed = True
        if self.handoff_refresh_id is not None:
            self.window.after_cancel(self.handoff_refresh_id)
            self.handoff_refresh_id = None
        self.window.after_cancel(self.poll_id)
        self.window.after_cancel(self.save_id)
        self.draft.close()
        self.agent_desktop_controls.close()
        self.window.destroy()
