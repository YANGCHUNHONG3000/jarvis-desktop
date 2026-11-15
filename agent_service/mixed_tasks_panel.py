"""Reviewed heterogeneous tasks; Tk owns widgets, workers own verification."""
from copy import deepcopy
import json
from pathlib import Path
import queue
import threading

from . import mixed_tasks as core, workspace_state
from .computer import ComputerError


def split_reviewed(root, client, stop):
    """Expose only an authenticated refusal; uncertain calls stay blocked."""
    try:
        return core.split(root, client, stop)
    except ComputerError as exc:
        if str(exc) != 'mixed_split_unsupported':
            raise
        view = core.inspect(root)
        if view['state'] != 'split_clarification':
            raise
        return view


def delivery_payload(records, current, submitted):
    """Clear only this panel's unchanged submission; keep any newer draft."""
    draft = current['payload']['draft']
    if submitted is not None and current['revision'] == submitted:
        draft = ''
    return {'draft': draft, 'records': deepcopy(records), 'source': None}


def actions(view):
    state = (view or {}).get('state')
    current = (view or {}).get('current') or {}
    resumable = current.get('summary', {}).get('resumable') is True
    return {
        'split': state == 'split_required',
        'answer': state in {'split_clarification', 'clarification'},
        'approve': state == 'review',
        'prepare': state == 'ready',
        'execute': state in {'preview', 'child_verified'} or
                   (current.get('kind') == 'windows' and state in {'paused', 'stopped'} and resumable),
        'resume': current.get('kind') == 'office_edit' and state != 'preview' and resumable,
        'deliver': state == 'complete',
        'revise': state == 'clarification' and revision_step(view)['kind'] == 'office_edit',
        'observe': state == 'observation_blocked',
        'rebind': bool((view or {}).get('can_rebind')),
        'bind': state == 'window_rebind_review',
    }


def revision_step(view):
    """Use the effective reviewed scope, including after a second refusal."""
    return deepcopy(view.get('current_step') or view['clarification']['step'])


def clarification_reason(view):
    reason = view['clarification']['reason']
    if reason == 'windows_intent_unsupported_or_ambiguous':
        return '当前窗口中没有可唯一核验的目标，或暂不支持这项操作。请补充控件名称、位置和要达到的状态；只能使用原来选择的窗口。'
    return reason


def manual_recovery(view):
    current = view.get('current') or {}
    return (view.get('state') == 'paused' and actions(view)['execute'] and
            bool(current.get('summary', {}).get('manual_attention')))


def window_label(window):
    return (f"{window.get('title', '')} · PID {window.get('pid')} / HWND {window.get('hwnd')}"
            f" · {window.get('image', '')}")


def replacement_lines(proposal):
    lines = ['原窗口：' + window_label(proposal['old_window']),
             '待确认新窗口：' + window_label(proposal['new_window'])]
    documents = proposal.get('documents')
    if documents:
        for key, label in (('old', '原任务文档'), ('new', '新窗口当前文档')):
            document = documents[key]
            lines.extend([f"{label}：{document['path']}",
                          f"  格式：{document['format'].upper()} · SHA-256：{document['sha256']}"])
        lines.append('已原生核对同一文件及字节；执行前仍会复核当前活动文档，切换到其他文档会停止。')
    else:
        lines.extend(['此确认指定新的操作窗口，不代表已证明它是同一目录或同一文档。',
                      '请核对实际打开的目录或文档，再检查下面的控件和剩余目标。'])
    lines.extend(['已完成目标（不会重做）：' + ', '.join(proposal.get('completed_ids', [])),
                  '剩余目标：' + (', '.join(proposal.get('remaining_ids', [])) or '确认窗口后重新生成预览')])
    observation = proposal.get('observation') or {}
    controls = observation.get('controls', [])
    labels = list(dict.fromkeys(str(c.get('name', '')) for c in controls if c.get('name')))
    lines.append('新窗口当前可见控件（节选）：' + '；'.join(labels[:16]))
    if proposal.get('remaining_goal'):
        lines.append('重新绑定后仅执行以下剩余目标：')
        lines.append(f"剩余动作上限：{proposal['remaining_goal'].get('max_steps', '待核验')}")
        lines.extend(preview_lines({'kind': 'windows', 'plan': proposal['remaining_goal']}))
    return lines


def state_line(view):
    state = view.get('state')
    labels = {'split_required': '等待拆分', 'split_clarification': '等待补充说明',
              'split_pending': '拆分结果待核查', 'review': '等待确认清单',
              'ready': '等待生成当前步预览', 'preview': '等待确认执行',
              'clarification': '等待本步补充说明', 'paused': '已暂停',
              'planning_pending': '规划结果待核查', 'unknown': '操作结果待核查',
              'observation_blocked': '等待处理窗口弹窗后重新观察',
              'window_rebind_review': '等待确认重开的新窗口',
              'complete': '全部完成'}
    pending_split = state in {'split_required', 'split_clarification', 'split_pending'}
    if manual_recovery(view):
        labels['paused'] = '等待处理应用弹窗'
    remaining = '尚未形成可执行清单' if pending_split else f"剩余 {view.get('remaining_steps', '?')} 步"
    return f"状态：{labels.get(state, state or '准备中')}；{remaining}"


def preview_lines(current):
    plan = current['plan']
    if current['kind'] == 'office_edit':
        lines = ['执行方式：Office 编辑适配器；保存副本并原生回读，保留格式和公式。']
        recovery = plan.get('recovery')
        completed = set(recovery.get('completed_edits', [])) if recovery else set()
        remaining = set(recovery.get('remaining_edits', [])) if recovery else set()
        for edit in plan['goal']['edits']:
            spec = edit['spec']
            slot = current['source_ids'][int(edit['id'][1:]) - 1]
            record = current['input_records'][int(slot[1:]) - 1]
            state = ('已核验，不重做' if edit['id'] in completed else
                     '待执行' if edit['id'] in remaining else '恢复状态待核验') if recovery else ''
            lines.append(f"{slot} · {'Word' if spec['kind'] == 'document' else 'Excel'} · {record['path']}" +
                         (f' · {state}' if state else ''))
            for change in spec['changes']:
                if 'cell' in change:
                    position = f"{change['sheet']}!{change['cell']}"
                elif set(change) <= {'paragraph_index', 'before', 'after'}:
                    position = f"正文段落 {change['paragraph_index'] + 1}"
                else:
                    position = json.dumps({k: v for k, v in change.items() if k not in {'before', 'after'}}, ensure_ascii=False)
                if recovery and edit['id'] in completed:
                    lines.append(f"  {position}（已核验，不重做）：{change.get('after')!s}")
                else:
                    lines.append(f"  {position}：{change.get('before')!s} → {change.get('after')!s}")
        return lines
    lines = ['执行方式：按控件自动选择受审后端；每步原生回读。']
    for row in current.get('windows_documents', []):
        document = row['document']
        lines.append(f"已核验目标文档：{document['path']} · {document['format'].upper()} · SHA-256 {document['sha256']}")
    for condition in plan['conditions']:
        lines.append(f"{condition['window']['title']} / {condition['selector'].get('name', '')}："
                     f"{condition['state']} → {condition['value']}；后续保持={condition.get('retain', False)}")
    return lines


class MixedTasksPanel:
    def __init__(self, *, root, context, workspace_context, windows, busy, on_busy,
                 apply, status, task_base):
        self.root, self.context, self.workspace_context = root, context, workspace_context
        self.windows, self.busy, self.on_busy = windows, busy, on_busy
        self.apply, self.status, self.task_base = apply, status, task_base
        self.dialog = None
        self.running = self.closing = self.closed = self.hide_pending = False
        self.stopped = threading.Event()
        self.messages = queue.Queue()
        self.task_root = self.view = self.submitted = None
        self.epoch = 0
        self.auto_delivery = None
        self.delivery_anchor = None
        root.after(100, self.poll)

    def _show(self):
        import tkinter as tk
        from tkinter import ttk
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.deiconify()
            self.dialog.lift()
            return
        self.dialog = tk.Toplevel(self.root)
        self.dialog.title('Jarvis · 混合任务清单')
        self.dialog.geometry('1080x760')
        self.dialog.protocol('WM_DELETE_WINDOW', self.hide)
        self.label = tk.StringVar(value='先拆分完整任务，再逐步检查预览并执行。')
        ttk.Label(self.dialog, textvariable=self.label, wraplength=1020).pack(anchor='w', padx=12, pady=8)
        frame = ttk.Frame(self.dialog)
        frame.pack(fill='both', expand=True, padx=12)
        self.detail = tk.Text(frame, wrap='word', height=28)
        self.detail.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(frame, command=self.detail.yview)
        scroll.pack(side='right', fill='y')
        self.detail.configure(yscrollcommand=scroll.set, state='disabled')
        bar = ttk.Frame(self.dialog)
        bar.pack(fill='x', padx=12, pady=8)
        self.buttons = {}
        for name, text, command in (
            ('split', '重新拆分（云端）', self.split),
            ('answer', '回答澄清问题', self.answer),
            ('approve', '确认拆分清单', self.approve),
            ('prepare', '生成当前步预览', self.prepare),
            ('execute', '确认执行当前步', self.execute),
            ('resume', '预览剩余操作', self.resume),
            ('revise', '修订当前步', self.revise),
            ('deliver', '成果接到下一任务', self.deliver),
            ('observe', '已处理弹窗，重新观察', self.reobserve),
            ('rebind', '选择重开的窗口…', self.rebind),
            ('bind', '确认新窗口（不执行）', self.approve_rebind),
            ('refresh', '重新核对任务', self.refresh)):
            button = ttk.Button(bar, text=text, command=command)
            count = len(self.buttons)
            button.grid(row=count // 4, column=count % 4, padx=(0, 5), pady=3, sticky='w')
            self.buttons[name] = button
        controls = ttk.Frame(self.dialog)
        controls.pack(fill='x', padx=12, pady=(0, 5))
        self.stop_button = ttk.Button(controls, text='停止', command=self.stop)
        self.stop_button.pack(side='left')
        self.pause_each = tk.BooleanVar(value=False)
        ttk.Checkbutton(controls, text='每项完成后暂停', variable=self.pause_each).pack(side='left', padx=8)
        ttk.Label(self.dialog, text='每次只执行已确认的当前步；窗口/控件变化会重新观察，未知作用不重放。关闭窗口保留原任务。').pack(anchor='w', padx=12, pady=(0, 10))
        self.render()

    def render(self):
        if self.dialog is None or not self.dialog.winfo_exists():
            return
        enabled = actions(self.view)
        for name, button in self.buttons.items():
            permitted = self.task_root is not None if name == 'refresh' else enabled[name]
            button.configure(state='normal' if permitted and not self.running else 'disabled')
        self.stop_button.configure(state='normal' if self.running else 'disabled')
        view = self.view or {}
        lines = [f"任务：{self.task_root or '尚未建立'}", state_line(view)]
        if view.get('instruction'):
            lines.append('\n完整指令：' + view['instruction'])
        for i, record in enumerate(view.get('records', []), 1):
            lines.append(f"s{i} 当前成果：{record['path']}")
        for i, window in enumerate(view.get('windows', []), 1):
            lines.append(f"w{i} 已绑定窗口：{window['title']}")
        for i, step in enumerate(view.get('steps', [])):
            if i == view['current_index'] and view.get('current_step'):
                step = view['current_step']
            marker = '已核验' if i < view['current_index'] else '当前' if i == view['current_index'] else '待做'
            lines.append(f"\n{i+1}. [{marker}] {'Office 编辑' if step['kind'] == 'office_edit' else 'Windows 操作'}\n{step['instruction']}\n来源 {', '.join(step['source_ids']) or '沿用成果'}；窗口 {', '.join(step['window_ids']) or '文件适配器'}")
        current = view.get('current')
        if current:
            lines.append('\n当前步具体预览（检查目标、修改内容及核验条件后再执行）：')
            lines.extend(preview_lines(current))
            if manual_recovery(view):
                lines.append('\n原应用出现阻挡弹窗。请在原窗口处理后，点击“确认执行当前步”；系统会重新观察，仅继续未完成目标。已完成的办公步骤保留。')
        if view.get('state') in {'clarification', 'split_clarification'}:
            lines.append('\n尚未执行的内容需要澄清：' + clarification_reason(view))
            lines.append('点击“回答澄清问题”补充说明即可，不必重写原指令；原任务、已有成果和旧拒绝记录保留。')
        if view.get('state') in {'unknown', 'planning_pending', 'split_pending'}:
            lines.append('\n已有调用/作用记录尚不能确认；已停止自动重试，原任务和回执保留。')
        if view.get('state') == 'observation_blocked':
            lines.append('\n当前窗口被弹窗阻挡，本步尚未调用模型或执行。请先在原应用处理弹窗，再点“已处理弹窗，重新观察”。')
            lines.append('重新观察后仍需审阅新预览；已完成的办公步骤和成果保留。')
        if view.get('window_rebind'):
            lines.append('\n新窗口身份与恢复范围：')
            lines.extend(replacement_lines(view['window_rebind']))
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('1.0', '\n'.join(lines))
        self.detail.configure(state='disabled')

    def _launch(self, operation, *, delivery_context=None, auto_delivery=None):
        if self.closed or self.closing or self.running or self.busy():
            self.status('当前任务正忙；未开始另一次混合任务操作。')
            return False
        self._show()
        self.running = True
        self.stopped.clear()
        self.epoch += 1
        epoch = self.epoch
        self.auto_delivery = (epoch, deepcopy(auto_delivery)) if auto_delivery is not None else None
        self.on_busy(True)
        self.label.set('正在核验或规划当前步骤；可停止，已完成步骤不会重做。')
        self.render()

        def work():
            result, error = None, None
            try:
                result = operation()
            except Exception as exc:
                # Stable application errors only; never expose arbitrary provider text.
                code = str(exc)
                error = code if code.isascii() and code.replace('_', '').isalnum() and len(code) < 100 else type(exc).__name__
            self.messages.put(('finished', epoch, result, error, delivery_context))
        try:
            threading.Thread(target=work, name='mixed-task', daemon=True).start()
        except Exception:
            self.running = False
            self.on_busy(False)
            self.label.set('后台任务未启动；内容已保留。')
            self.render()
            return False
        return True

    def new(self):
        if self.closed or self.closing or self.running or self.busy():
            self.status('当前任务正忙，稍后再建立混合清单。')
            return False
        context = deepcopy(self.context())
        if context['unavailable'] or not context['instruction'] or not context['records']:
            self.status('请先输入混合指令，并选择已核验的 Office 来源或当前成果批次。')
            return False
        windows = deepcopy(self.windows())
        workspace = deepcopy(self.workspace_context())
        ticket = deepcopy(workspace['revision'])
        self.view, self.task_root, self.submitted = None, None, ticket
        self.delivery_anchor = workspace
        def operation():
            from .model import CloudClient
            from .windows_access import AutoWindowsBackend
            targets = windows or AutoWindowsBackend().list_windows(stop=self.stopped.is_set)
            if not windows:
                if not targets:
                    raise ValueError('mixed_windows_selection_missing')
                if len(targets) > 8:
                    raise ValueError('mixed_windows_selection_required')
            root = core.create(context['instruction'], context['records'], targets, task_base=self.task_base)
            self.messages.put(('created', self.epoch, str(root), None, None))
            return split_reviewed(root, CloudClient(should_stop=self.stopped.is_set), self.stopped.is_set)
        return self._launch(operation)

    def split(self):
        if not actions(self.view)['split']:
            return False
        root = self.task_root
        def operation():
            from .model import CloudClient
            return split_reviewed(root, CloudClient(should_stop=self.stopped.is_set), self.stopped.is_set)
        return self._launch(operation)

    def answer(self, answer=None, source_ids=None, *, window_ids=None):
        if not actions(self.view)['answer'] or self.running or self.busy():
            return False
        if answer is None:
            import tkinter as tk
            from tkinter import ttk
            snapshot, task_root = deepcopy(self.view), self.task_root
            dialog = tk.Toplevel(self.dialog)
            dialog.title('Jarvis · 补充说明后继续原任务')
            dialog.geometry('780x450')
            dialog.transient(self.dialog)
            ttk.Label(dialog, text=clarification_reason(snapshot), wraplength=740).pack(anchor='w', padx=12, pady=8)
            original = (snapshot['instruction'] if snapshot['state'] == 'split_clarification'
                        else revision_step(snapshot)['instruction'])
            ttk.Label(dialog, text='原指令保留：' + original, wraplength=740).pack(anchor='w', padx=12)
            ttk.Label(dialog, text='只填写对上面问题的补充说明：').pack(anchor='w', padx=12, pady=(8, 0))
            text = tk.Text(dialog, height=5, wrap='word')
            text.pack(fill='x', padx=12, pady=6)
            choices = []
            windows_step = (snapshot['state'] == 'clarification' and
                            revision_step(snapshot)['kind'] == 'windows')
            if snapshot['state'] == 'clarification':
                slots = revision_step(snapshot)['window_ids' if windows_step else 'source_ids']
                for slot in slots:
                    item = snapshot['windows' if windows_step else 'records'][int(slot[1:])-1]
                    label = item['title'] if windows_step else Path(item['path']).name
                    value = tk.BooleanVar(value=True)
                    choices.append((slot, value))
                    ttk.Checkbutton(dialog, text=f"{slot} · {label}", variable=value).pack(anchor='w', padx=12)
            limit = (4000 if snapshot['state'] == 'split_clarification' else 1000) - len(original) - len('\n补充说明：')
            note = tk.StringVar(value=f'最多补充 {max(0, limit)} 字；仅保存答案，下一份预览仍需确认。')
            ttk.Label(dialog, textvariable=note, wraplength=740).pack(anchor='w', padx=12, pady=8)
            def submit():
                if self.task_root != task_root or self.view != snapshot:
                    note.set('清单状态已变化，请关闭后重新检查。'); return
                value = text.get('1.0', 'end-1c').strip()
                selected = [slot for slot, flag in choices if flag.get()] if choices else None
                if not value or len(value) > limit or choices and not selected:
                    note.set('请在长度限制内填写答案，并保留至少一个原目标。'); return
                if self.answer(value, [] if windows_step else selected,
                               window_ids=selected if windows_step else None):
                    dialog.destroy()
            ttk.Button(dialog, text='保存补充说明（不执行）', command=submit).pack(side='left', padx=12)
            ttk.Button(dialog, text='取消', command=dialog.destroy).pack(side='left')
            dialog.grab_set()
            text.focus_set()
            return True
        root, requested, selected = self.task_root, answer, deepcopy(source_ids)
        windows = deepcopy(window_ids)
        if windows is None:
            return self._launch(lambda: core.answer(root, requested, selected))
        return self._launch(lambda: core.answer(root, requested, selected, window_ids=windows))

    def restore(self, path=None):
        if self.closed or self.closing or self.running or self.busy():
            return False
        if path is None:
            from tkinter import filedialog
            path = filedialog.askdirectory(parent=self.root, title='找回原混合任务目录', initialdir=str(core.BASE))
        if not path:
            return False
        self.task_root, self.submitted, self.view = str(Path(path)), None, None
        self.delivery_anchor = deepcopy(self.workspace_context())
        return self._launch(lambda: core.inspect(self.task_root))

    def approve(self):
        if not actions(self.view)['approve']:
            return False
        root, sha = self.task_root, self.view['plan_sha256']
        return self._launch(lambda: core.approve(root, sha))

    def prepare(self):
        if not actions(self.view)['prepare']:
            return False
        root = self.task_root
        def operation():
            from .model import CloudClient
            return core.prepare(root, CloudClient(should_stop=self.stopped.is_set), self.stopped.is_set)
        return self._launch(operation)

    def execute(self):
        if not actions(self.view)['execute']:
            return False
        root, sha = self.task_root, self.view['current']['plan_sha256']
        pause = bool(self.pause_each.get()) if hasattr(self, 'pause_each') else False
        current, anchor = deepcopy(self.workspace_context()), self.delivery_anchor
        automatic = None
        if (anchor is not None and not anchor['unavailable'] and not current['unavailable']
                and anchor['payload']['records'] in [self.view.get('initial_records'), self.view.get('records')]
                and all(anchor['payload'][key] == current['payload'][key] for key in ('records', 'source'))):
            automatic = current
        return self._launch(lambda: core.execute(root, sha, self.stopped.is_set, pause_after_step=pause),
                            auto_delivery=automatic)

    def reobserve(self):
        if not actions(self.view)['observe']:
            return False
        root = self.task_root
        def operation():
            core.recover_observation(root)
            from .model import CloudClient
            return core.prepare(root, CloudClient(should_stop=self.stopped.is_set), self.stopped.is_set)
        return self._launch(operation)

    def refresh(self):
        if self.task_root is None:
            return False
        root = self.task_root
        return self._launch(lambda: core.inspect(root))

    def rebind(self, window_id=None, new_window=None):
        if not actions(self.view)['rebind'] or self.running or self.busy():
            return False
        root = self.task_root
        if window_id is not None and new_window is not None:
            replacement = deepcopy(new_window)
            return self._launch(lambda: core.propose_window_rebind(
                root, window_id, replacement, stop=self.stopped.is_set))
        def operation():
            from .windows_access import AutoWindowsBackend
            current = core.inspect(root)
            windows = AutoWindowsBackend().list_windows(stop=self.stopped.is_set)
            if type(windows) is not list or len(windows) >= 200:
                raise ComputerError('mixed_rebind_inventory_incomplete')
            return {'state': 'rebind_selection', 'root': str(root), 'view': current,
                    'candidates': windows}
        return self._launch(operation)

    def _choose_replacement(self, snapshot, candidates):
        import tkinter as tk
        from tkinter import ttk
        dialog = tk.Toplevel(self.dialog)
        dialog.title('Jarvis · 选择重开的窗口')
        dialog.geometry('980x360')
        dialog.transient(self.dialog)
        root = self.task_root
        slots = snapshot['current_step']['window_ids']
        ttk.Label(dialog, text='只替换当前未完成步骤的窗口；先在原应用重新打开正确目录或文档。',
                  wraplength=940).pack(anchor='w', padx=12, pady=10)
        old_choice = ttk.Combobox(dialog, state='readonly', width=125,
            values=[f"{s} · {window_label(snapshot['windows'][int(s[1:])-1])}" for s in slots])
        old_choice.pack(fill='x', padx=12)
        old_choice.current(0)
        ttk.Label(dialog, text='选择新窗口（不会仅凭相同标题自动绑定）：').pack(anchor='w', padx=12, pady=8)
        new_choice = ttk.Combobox(dialog, state='readonly', width=125)
        new_choice.pack(fill='x', padx=12)
        available = []
        def update(_event=None):
            old = snapshot['windows'][int(slots[old_choice.current()][1:])-1]
            available[:] = [w for w in candidates if all(w.get(k) == old.get(k)
                              for k in ('image', 'class_name', 'profile')) and w.get('hwnd') != old.get('hwnd')]
            new_choice.configure(values=[window_label(w) for w in available])
            new_choice.set('')
        old_choice.bind('<<ComboboxSelected>>', update)
        update()
        note = tk.StringVar(value='选择后先原生核验并展示新观察；确认身份与执行操作分别审批，不调用云模型。')
        ttk.Label(dialog, textvariable=note, wraplength=940).pack(anchor='w', padx=12, pady=16)
        def submit():
            if self.task_root != root or self.view != snapshot:
                note.set('原任务状态已变化，请关闭后重新核对。'); return
            selected = new_choice.current()
            if not 0 <= selected < len(available):
                note.set('请选择一个实际重开的窗口；无候选时先打开正确窗口，再重新选择。'); return
            if self.rebind(slots[old_choice.current()], available[selected]):
                dialog.destroy()
        ttk.Button(dialog, text='核验所选新窗口（不执行）', command=submit).pack(side='left', padx=12)
        ttk.Button(dialog, text='取消', command=dialog.destroy).pack(side='left')
        dialog.grab_set()

    def approve_rebind(self):
        if not actions(self.view)['bind']:
            return False
        root = self.task_root
        sha = self.view['window_rebind']['proposal_sha256']
        return self._launch(lambda: core.approve_window_rebind(root, sha, stop=self.stopped.is_set))

    def revise(self, instruction=None, source_ids=None):
        if not actions(self.view)['revise'] or self.running or self.busy():
            return False
        if instruction is None:
            import tkinter as tk
            from tkinter import ttk
            snapshot, task_root = deepcopy(self.view), self.task_root
            dialog = tk.Toplevel(self.dialog)
            dialog.title('Jarvis · 修订未执行的 Office 步骤')
            dialog.geometry('760x420')
            dialog.transient(self.dialog)
            ttk.Label(dialog, text=snapshot['clarification']['reason'], wraplength=720).pack(anchor='w', padx=12, pady=8)
            ttk.Label(dialog, text='只说明本步要改的内容；成果交接由清单处理。').pack(anchor='w', padx=12)
            text = tk.Text(dialog, height=7, wrap='word')
            text.pack(fill='x', padx=12, pady=6)
            step = revision_step(snapshot)
            text.insert('1.0', step['instruction'])
            ttk.Label(dialog, text='选择本步需要编辑的已有成果（未选成果继续保留）：').pack(anchor='w', padx=12)
            choices = []
            for slot in step['source_ids']:
                record = snapshot['records'][int(slot[1:])-1]
                value = tk.BooleanVar(value=True)
                choices.append((slot, value))
                kind = 'Word' if record['path'].lower().endswith('.docx') else 'Excel'
                ttk.Checkbutton(dialog, text=f"{kind} · {Path(record['path']).name}", variable=value).pack(anchor='w', padx=12)
            note = tk.StringVar(value='本次确认只保存修订；随后“生成当前步预览”才会调用模型并记账。')
            ttk.Label(dialog, textvariable=note, wraplength=720).pack(anchor='w', padx=12, pady=8)
            def submit():
                if self.task_root != task_root or self.view != snapshot:
                    note.set('清单状态已变化，请关闭后重新检查。')
                    return
                value = text.get('1.0', 'end-1c').strip()
                selected = [slot for slot, flag in choices if flag.get()]
                if not value or len(value) > 1000 or not selected:
                    note.set('请输入不超过 1000 字的明确指令，并至少选择一份成果。')
                    return
                if self.revise(value, selected):
                    dialog.destroy()
            ttk.Button(dialog, text='确认修订（不执行）', command=submit).pack(side='left', padx=12)
            ttk.Button(dialog, text='取消', command=dialog.destroy).pack(side='left')
            dialog.grab_set()
            text.focus_set()
            return True
        root, requested, selected = self.task_root, instruction, deepcopy(source_ids)
        return self._launch(lambda: core.revise(root, requested, selected))

    def resume(self):
        if not actions(self.view)['resume']:
            return False
        root = self.task_root
        return self._launch(lambda: core.resume_preview(root))

    def deliver(self):
        if not actions(self.view)['deliver']:
            return False
        snapshot = deepcopy(self.workspace_context())
        if snapshot['unavailable']:
            self.status('主界面来源仍在变化，请稍后接入成果。')
            return False
        root, submitted = self.task_root, deepcopy(self.submitted)
        def operation():
            records = core.outputs(root)
            return workspace_state.verify(delivery_payload(records, snapshot, submitted), self.task_base)
        return self._launch(operation, delivery_context=snapshot)

    def poll(self):
        if self.closed:
            return
        try:
            while True:
                kind, epoch, result, error, snapshot = self.messages.get_nowait()
                if epoch != self.epoch:
                    continue
                if kind == 'created':
                    self.task_root = result
                    self.render()
                    continue
                self.running = False
                self.on_busy(False)
                if self.closing:
                    self.close()
                    return
                if error:
                    reasons = {
                        'mixed_windows_selection_missing': '未发现可用的 Windows 窗口。请先打开所需窗口，再到“Windows 目标”选取并观察它，然后重新建立混合清单；尚未创建任务或调用模型。',
                        'mixed_windows_selection_required': '发现超过 8 个 Windows 窗口，尚未自动选取。请到“Windows 目标”选取并观察本次所需窗口，再重新建立混合清单；尚未创建任务或调用模型。',
                        'mixed_office_qualification_unavailable': 'Office 适配器尚未通过启用评审；本步未调用模型。完成评审后可找回原清单继续。',
                        'edit_adapter_limit_reached': '当前仍是限次试用模式；完成正式启用评审后可找回原清单继续。',
                        'edit_adapter_stable_failure': 'Office 曾执行失败，已停用新任务。原任务与回执保留，须经修复审查才能重新启用。',
                        'edit_adapter_stable_pending': 'Office 有未完成或作用未明的操作。请先找回原任务核验，不能另起任务重做。',
                        'edit_adapter_stable_release_not_approved': 'Office 正式资格尚待测试和独立审查；本步未执行。',
                        'mixed_rebind_inventory_incomplete': '窗口列表不完整，不能确认新窗口；原任务保留。',
                        'mixed_wps_document_changed': '当前 WPS 文档与原任务的文件路径或字节不一致，已停止。请切回原文件，再重新核对任务并选择新窗口；不要凭同名标题确认。',
                        'mixed_wps_document_original_required': '原任务缺少关闭前的文档身份证明，不能事后认定新窗口就是原文件。原任务和成果保留，本次没有继续操作。',
                        'mixed_wps_document_evidence_changed': '文档身份证明不完整或已变化，已停止；原任务和成果保留，请核对记录后再恢复。',
                        'windows_visual_document_identity_unavailable': '无法确认 WPS 当前活动文档。请让所需文件成为当前页签并关闭阻挡弹窗，再重新核对任务；尚未确认新窗口。',
                        'windows_visual_document_unsaved': 'WPS 当前文档有未保存修改，不能与原文件字节核对。请先在本地处理，再重新核对任务。',
                        'mixed_window_rebind_target_unavailable': '新窗口中尚未找到可核验的剩余控件。请先在原应用显示相应目录、面板或控件，再点“重新核对任务”选择新窗口；尚未执行，旧成果保留。',
                        'mixed_window_rebind_old_window_present': '原窗口尚未关闭，不能把另一窗口当成原任务。请核对原窗口，再重新选择。',
                        'mixed_window_rebind_observation_changed': '新窗口内容已变化，未确认或执行。请重新核对任务并审阅新的窗口观察。',
                        'mixed_window_rebind_approval_expired': '这份窗口确认已过期，未继续执行。原任务与成果保留，请重新核对并生成新的窗口确认。',
                    }
                    self.label.set(reasons.get(error,
                        f'本步停止：{error}。原任务已保留；可找回重新核验，不会重建或重放。'))
                    # A failed call invalidates the visible approval; restore is read-only.
                    self.view = None
                elif result.get('state') == 'rebind_selection':
                    self.view = result['view']
                    if not self.stopped.is_set() and actions(self.view)['rebind'] and not self.hide_pending:
                        self._choose_replacement(deepcopy(self.view), result['candidates'])
                elif snapshot is not None:
                    if self.stopped.is_set() or self.workspace_context() != snapshot:
                        self.label.set('主界面草稿或来源已变化，未覆盖；成果保留，可重新点击接续。')
                    elif self.apply(result):
                        self.label.set('已把核验成果接到主界面；新草稿保留，请明确开始下一任务。')
                else:
                    self.view, self.task_root = result, result['root']
                    self.label.set('请生成下一份预览；已核验步骤不会重做。' if result['state'] == 'ready' else
                                   '请先处理原应用弹窗；随后重新观察或确认继续，已完成步骤不会重做。' if result['state'] == 'observation_blocked' or manual_recovery(result) else
                                   '请回答澄清问题后继续原任务：' + clarification_reason(result) if result['state'] in {'clarification', 'split_clarification'} else
                                   '补充说明已保存；请重新拆分，随后审阅清单。' if result['state'] == 'split_required' else
                                   '请检查清单状态及当前预览。')
                self.render()
                automatic = self.auto_delivery
                self.auto_delivery = None
                if (not error and snapshot is None and result['state'] == 'complete'
                        and automatic is not None and automatic[0] == epoch
                        and not self.stopped.is_set() and not self.hide_pending):
                    initial, current = automatic[1], self.workspace_context()
                    if (not initial['unavailable'] and not current['unavailable']
                            and all(initial['payload'][key] == current['payload'][key] for key in ('records', 'source'))):
                        self.deliver()
                    else:
                        self.label.set('成果已完成；主界面来源已变化，未自动覆盖。可点击“成果接到下一任务”。')
                if self.hide_pending:
                    self.hide_pending = False
                    self.hide()
        except queue.Empty:
            pass
        finally:
            if not self.closed:
                self.root.after(100, self.poll)

    def stop(self):
        self.stopped.set()

    def hide(self):
        if self.running:
            self.hide_pending = True
            self.stop()
            self.label.set('正在停止，等待保存恢复记录后再关闭。')
        elif self.dialog is not None:
            self.dialog.withdraw()

    def close(self):
        self.closing = True
        self.stop()
        if self.running:
            return
        self.closed = True
        if self.dialog is not None and self.dialog.winfo_exists():
            self.dialog.destroy()
