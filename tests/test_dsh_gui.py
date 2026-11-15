"""Queue/Event and workspace boundaries of the DSH GUI bridge, without Tk/API."""
from copy import deepcopy
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from agent_service import dsh_gui as gui, office_scope_panel
from agent_service.computer import ComputerError, write_new
from test_office_task_entry import DeferredThread


class Widget:
    def __init__(self, *args, **kwargs):
        self.alive, self.handlers, self.options, self.destroy_calls = True, {}, kwargs, 0
    def pack(self, **kwargs): pass
    def configure(self, **kwargs): self.options.update(kwargs)
    def title(self, value): pass
    def geometry(self, value): pass
    def transient(self, value): pass
    def insert(self, *args): pass
    def yview(self, *args): pass
    def set(self, *args): pass
    def grab_set(self): pass
    def winfo_exists(self): return self.alive
    def protocol(self, event, callback): self.handlers[event] = callback
    def bind(self, event, callback, **kwargs): self.handlers[event] = callback
    def destroy(self):
        if not self.alive: raise RuntimeError('widget already destroyed')
        self.destroy_calls += 1
        self.alive = False
        if '<Destroy>' in self.handlers:
            self.handlers['<Destroy>'](SimpleNamespace(widget=self))


def plan(): return {'sha256': 'a' * 64, 'prepared_at': time.time()}


def test_review_returns_first_exact_answer_and_copies_plan():
    original = plan()
    request = gui.Review(original)
    original['sha256'] = 'b' * 64
    assert request.plan['sha256'] == 'a' * 64
    request.finish(request.plan['sha256'])
    request.finish(None)
    assert request.wait(threading.Event()) == 'a' * 64


@pytest.mark.parametrize('reason', ['stop', 'expiry'])
def test_review_wait_cancellation_or_expiry_returns_none(reason):
    request, stopped = gui.Review(plan()), threading.Event()
    if reason == 'stop': stopped.set()
    else: request.deadline = 0
    assert request.wait(stopped) is None and request.done.is_set()
    request.finish('a' * 64)
    assert request.wait(stopped) is None


def test_review_deadline_is_bounded_by_plan_ttl(monkeypatch):
    monkeypatch.setattr(gui.time, 'time', lambda: 1000.0)
    monkeypatch.setattr(gui.time, 'monotonic', lambda: 50.0)
    assert gui.Review({'sha256': 'a' * 64, 'prepared_at': 1000}).deadline == 140
    assert gui.Review({'sha256': 'a' * 64, 'prepared_at': 889}).deadline == 57
    assert gui.Review({'sha256': 'a' * 64, 'prepared_at': 800}).deadline == 50


@pytest.fixture
def entry(tmp_path, monkeypatch):
    DeferredThread.pending = []
    monkeypatch.setattr(gui.threading, 'Thread', DeferredThread)
    worker = [False]
    records = [{'path': str(tmp_path / name), 'sha256': str(i) * 64}
               for i, name in enumerate(('word.docx', 'sheet.xlsx', 'unselected.docx'), 1)]
    context = {'instruction': '修改所选办公成果', 'records': deepcopy(records[:2]),
               'binding': {'scope': 'original'}, 'unavailable': False}
    workspace = {'payload': {'draft': context['instruction'], 'records': deepcopy(records), 'source': None},
                 'revision': {'generation': 1, 'draft': 1}, 'binding': {'sources': 'original'}, 'unavailable': False}
    calls = {'busy': [], 'status': [], 'apply': [], 'verify': [], 'selector': [], 'prepared': [], 'run': [], 'inspect': []}
    busy = [False]
    def status(value):
        assert not worker[0], 'worker used UI status'
        calls['status'].append(value)
    def on_busy(value):
        assert not worker[0], 'worker updated UI busy state'
        busy[0] = value; calls['busy'].append(value)
    def prepare(instruction, records, **kwargs):
        assert worker[0]
        calls['prepared'].append((instruction, deepcopy(records)))
        run_root = tmp_path / 'run'; run_root.mkdir(exist_ok=True)
        return {'root': str(run_root), 'catalog': {'offline': 'catalog'}}
    def select(root, catalog, callback):
        assert not worker[0]
        selector = Widget()
        selector.choose = callback
        calls['selector'].append(selector)
        return selector
    def verify(payload, task_base):
        assert worker[0], 'workspace verification ran on UI thread'
        calls['verify'].append(deepcopy(payload))
        return {'verified': deepcopy(payload)}
    monkeypatch.setattr(gui.service, 'prepare', prepare)
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', select)
    monkeypatch.setattr(gui.workspace_state, 'verify', verify)
    instance = gui.DshOfficeEntry(root=object(), context=lambda: context, workspace_context=lambda: workspace,
        busy=lambda: busy[0], on_busy=on_busy, apply=lambda value: calls['apply'].append(value) or True,
        status=status, task_base=tmp_path)
    instance.test = SimpleNamespace(worker=worker, records=records, context=context, workspace=workspace,
                                    calls=calls, busy=busy, tmp=tmp_path)
    return instance


def work(entry, kind):
    entry.test.worker[0] = True
    try: DeferredThread.run('dsh-gui-' + kind)
    finally: entry.test.worker[0] = False


def scoped(entry):
    assert entry.start()
    assert not entry.start()
    work(entry, 'prepare'); entry.poll()
    assert entry.phase == 'scope'
    return entry.test.calls['selector'][-1]


def ticket(entry):
    entry.snapshot = deepcopy(entry.test.context)
    entry.anchor = deepcopy(entry.test.workspace)
    entry.submitted = deepcopy(entry.anchor['revision'])
    entry.last_root = entry.test.tmp / 'ticket'; entry.last_root.mkdir()
    write_new(entry.last_root / 'gui-ticket.json', {'records': entry.test.records,
              'submitted': entry.submitted, 'source_binding': entry.snapshot['binding']})
    selected = [deepcopy(entry.test.records[0])]
    current = [{'path': str(entry.test.tmp / 'edited-word.docx'), 'sha256': 'e' * 64}]
    return {'office': {'blocked_unknown': False, 'completed_targets': [{'at': {'paragraph_index': 1}}],
                       'current_records': current}, 'input_records': selected}


def test_scope_close_releases_busy_and_source_change_prevents_run(entry, monkeypatch):
    monkeypatch.setattr(gui.service, 'run', lambda *a, **k: pytest.fail('changed source dispatched'))
    selector = scoped(entry)
    entry.test.context['binding'] = {'scope': 'changed'}
    selector.choose({'scope': [{'locations': [{'paragraph_index': 1}]}]})
    # The existing scope selector closes itself after invoking its callback.
    selector.destroy()
    assert entry.stopped.is_set()
    assert entry.phase == 'idle' and entry.test.calls['busy'] == [True, False]
    assert not (entry.run_root / 'gui-ticket.json').exists()
    assert selector.destroy_calls == 1


def test_manual_scope_close_releases_busy_without_task(entry):
    selector = scoped(entry)
    selector.destroy()
    assert entry.phase == 'idle' and entry.stopped.is_set() and not entry.test.busy[0]
    assert not any(thread.name == 'dsh-gui-run' for thread in DeferredThread.pending)


@pytest.mark.parametrize('failure', ['source_check', 'ticket_write'])
def test_scope_callback_exception_releases_busy_without_dispatch_or_double_destroy(entry, monkeypatch, failure):
    selector = scoped(entry)
    def broken(*args, **kwargs): raise OSError('injected local callback failure')
    if failure == 'source_check': monkeypatch.setattr(entry, '_source_current', broken)
    else: monkeypatch.setattr(gui, 'write_new', broken)
    monkeypatch.setattr(gui.service, 'run', lambda *a, **k: pytest.fail('failed scope dispatched'))
    selector.choose({'scope': [{'locations': [{'paragraph_index': 1}]}]})
    assert entry.stopped.is_set() and entry.phase == 'idle' and not entry.test.busy[0]
    assert not DeferredThread.pending and selector.alive
    selector.destroy()
    assert selector.destroy_calls == 1
    assert '范围核验失败，未执行：OSError' in entry.test.calls['status'][-1]


def test_close_while_worker_running_waits_for_receipt_then_releases_busy(entry):
    assert entry.start()
    entry.close()
    assert entry.test.busy[0] and entry.stopped.is_set()
    work(entry, 'prepare'); entry.poll()
    assert entry.phase == 'idle' and not entry.test.busy[0] and not entry.test.calls['selector']


def test_close_wakes_pending_review_waiter(entry):
    request = gui.Review(plan())
    entry.phase = 'run'
    entry.review_request = request
    entry.on_busy(True)
    entry.close()
    assert request.done.is_set() and request.wait(entry.stopped) is None
    entry.messages.put(('run', {'status': 'stopped'}, None))
    entry.poll()
    assert not entry.test.busy[0] and entry.phase == 'idle'


def install_fake_tk(monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    from agent_service import computer_agent
    buttons = {}
    def button(*args, **kwargs):
        result = Widget(*args, **kwargs); buttons[kwargs['text']] = kwargs['command']; return result
    monkeypatch.setattr(tk, 'Toplevel', Widget)
    monkeypatch.setattr(tk, 'Text', Widget)
    for name in ('Scrollbar', 'Frame', 'Label'): monkeypatch.setattr(ttk, name, Widget)
    monkeypatch.setattr(ttk, 'Button', button)
    monkeypatch.setattr(computer_agent, 'describe', lambda value: 'Original before/after diff ' + value['sha256'])
    return buttons


def test_long_window_scope_instruction_scrolls_without_displacing_actions(entry, monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    created, packed = [], []

    class LayoutWidget(Widget):
        def __init__(self, parent=None, **kwargs):
            super().__init__(parent, **kwargs)
            self.parent, self.inserted = parent, []
            created.append(self)
        def pack(self, **kwargs):
            self.packing = kwargs
            packed.append(self)
        def insert(self, *args): self.inserted.append(args)
        def geometry(self, value): self.geometry_value = value

    for name in ('Toplevel', 'Text', 'Listbox'):
        monkeypatch.setattr(tk, name, LayoutWidget)
    for name in ('Frame', 'Scrollbar', 'Label', 'Button'):
        monkeypatch.setattr(ttk, name, LayoutWidget)
    entry.snapshot = deepcopy(entry.test.context)
    instruction = ('先切换资源管理器标签，再核对完整办公内容；\n' * 80) + '不可省略的任务末尾'
    entry.snapshot['instruction'] = instruction
    entry._show_windows({'windows': [{'hwnd': 91, 'pid': 22, 'title': 'Explorer',
                                     'image': 'C:/Windows/explorer.exe', 'class_name': 'CabinetWClass'}]})
    assert entry.dialog.geometry_value == '950x500'
    instruction_widget, = [w for w in created if w.inserted and w.inserted[0][0] == '1.0']
    assert instruction_widget.inserted == [('1.0', '本次指令：\n' + instruction)]
    assert instruction_widget.options['height'] == 4 and instruction_widget.options['state'] == 'disabled'
    scrollbar, = [w for w in created if w.options.get('command') == instruction_widget.yview]
    assert instruction_widget.options['yscrollcommand'] == scrollbar.set
    assert scrollbar.packing == {'side': 'right', 'fill': 'y'}
    buttons = [w for w in created if w.options.get('text') in ('确认所选窗口范围', '取消')]
    assert len(buttons) == 2 and buttons[0].parent is buttons[1].parent
    row = buttons[0].parent
    assert packed[0] is row and row.packing['side'] == 'bottom'
    assert row.parent is entry.dialog and entry.phase == 'window'
    assert entry.window_index is None and entry.test.calls['run'] == []


@pytest.mark.parametrize('change_source', [False, True])
def test_review_ui_approves_exact_sha_only_while_sources_match(entry, monkeypatch, change_source):
    buttons = install_fake_tk(monkeypatch)
    entry.snapshot = deepcopy(entry.test.context)
    request = gui.Review(plan())
    entry._show_review(request)
    if change_source: entry.test.context['records'][0]['sha256'] = 'f' * 64
    buttons['确认这些修改']()
    assert request.answer == (None if change_source else request.plan['sha256'])
    assert request.done.is_set() and entry.dialog is None
    assert entry.stopped.is_set() is change_source


def test_review_expiry_poll_wakes_worker_and_destroys_dialog(entry, monkeypatch):
    install_fake_tk(monkeypatch)
    entry.snapshot = deepcopy(entry.test.context)
    request = gui.Review(plan())
    entry._show_review(request)
    dialog = entry.dialog
    request.deadline = 0
    entry.poll()
    assert request.done.is_set() and entry.stopped.is_set() and not dialog.alive


def test_worker_timeout_before_ui_poll_still_closes_modal(entry, monkeypatch):
    install_fake_tk(monkeypatch)
    entry.snapshot = deepcopy(entry.test.context)
    entry.phase = 'run'; entry.on_busy(True)
    request = gui.Review(plan())
    entry._show_review(request)
    dialog = entry.dialog
    request.deadline = 0
    assert request.wait(threading.Event()) is None and request.done.is_set()
    entry.poll()
    assert not dialog.alive and entry.dialog is None and entry.review_request is None
    assert entry.test.busy[0], 'worker still owns the run until its terminal receipt'
    entry.messages.put(('run', {'status': 'stopped'}, None)); entry.poll()
    assert not entry.test.busy[0]


def test_ui_poll_failure_cancels_but_does_not_release_running_worker(entry, monkeypatch):
    entry.phase = 'run'; entry.on_busy(True)
    def broken(request): raise ComputerError('failed to show a bound review')
    monkeypatch.setattr(entry, '_show_review', broken)
    request = gui.Review(plan())
    entry.messages.put(('review', request, None))
    entry.poll()
    assert entry.stopped.is_set() and request.done.is_set()
    assert entry.test.busy[0] and entry.phase == 'run' and not entry.start()
    entry.messages.put(('run', {'status': 'stopped'}, None)); entry.poll()
    assert not entry.test.busy[0] and entry.phase == 'idle'


def test_merge_outputs_keeps_unselected_sources_and_rejects_wrong_origin(entry):
    original = entry.test.records
    selected = [deepcopy(original[1])]
    current = [{'path': str(entry.test.tmp / 'edited.xlsx'), 'sha256': 'f' * 64}]
    merged = gui.merge_outputs(original, selected, current)
    assert merged == [original[0], current[0], original[2]]
    merged[0]['sha256'] = 'changed'
    assert original[0]['sha256'] == '1' * 64
    with pytest.raises(ComputerError, match='delivery_invalid'): gui.merge_outputs(original, selected, [])
    with pytest.raises(ComputerError, match='origin_changed'): gui.merge_outputs(original, current, current)


@pytest.mark.parametrize('new_draft', [False, True])
def test_delivery_keeps_unselected_sources_and_preserves_current_draft(entry, new_draft):
    checked = ticket(entry)
    if new_draft:
        entry.test.workspace['payload']['draft'] = '用户刚输入的新任务'
        entry.test.workspace['revision']['draft'] = 2
    entry._deliver(checked)
    work(entry, 'delivery'); entry.poll()
    payload = entry.test.calls['apply'][0]['verified']
    assert payload['records'] == [checked['office']['current_records'][0], *entry.test.records[1:]]
    assert payload['draft'] == ('用户刚输入的新任务' if new_draft else entry.test.context['instruction'])
    assert payload['source'] is None and not entry.test.busy[0]


@pytest.mark.parametrize('claimed_complete', [False, True])
def test_partial_delivery_preserves_whole_request_regardless_of_model_completion_claim(entry, claimed_complete):
    instruction = '将Word预算说明改为已复核，再把Excel金额改为82'
    entry.test.context['instruction'] = instruction
    entry.test.workspace['payload']['draft'] = instruction
    checked = ticket(entry)  # Only the Word modification has verified evidence.
    checked.update(complete=claimed_complete, upstream={'answer': '全部要求已完成'})
    entry._deliver(checked)
    work(entry, 'delivery'); entry.poll()
    payload = entry.test.calls['apply'][0]['verified']
    assert payload['draft'] == instruction
    assert payload['records'][1] == entry.test.records[1]
    assert entry.test.calls['status'][-1] == '已核验修改已接入下一任务；任务文字保留，请核对剩余要求。'


def test_zero_target_delivery_does_not_adopt_model_completion_claim(entry):
    checked = ticket(entry)
    checked['complete'] = True
    checked['office']['completed_targets'] = []
    entry._deliver(checked)
    assert not DeferredThread.pending and not entry.test.calls['verify'] and not entry.test.calls['apply']
    assert entry.test.workspace['payload']['draft'] == entry.test.context['instruction']


def test_delivery_worker_result_cas_does_not_overwrite_new_input(entry):
    checked = ticket(entry)
    entry._deliver(checked)
    work(entry, 'delivery')
    entry.test.workspace['payload']['draft'] = '验证过程中用户新输入'
    entry.test.workspace['revision']['draft'] = 2
    entry.poll()
    assert entry.test.calls['apply'] == [] and not entry.test.busy[0]


def test_delivery_rejects_changed_workspace_sources_before_verification(entry):
    checked = ticket(entry)
    entry.test.workspace['payload']['records'][0]['sha256'] = 'c' * 64
    entry._deliver(checked)
    assert not DeferredThread.pending and entry.test.calls['verify'] == [] and entry.test.calls['apply'] == []


def window_phase(entry, monkeypatch):
    data = {'root': str(entry.test.tmp / 'run'), 'catalog': {'offline': 'catalog'},
            'windows': [{'hwnd': 91, 'pid': 22, 'title': 'One actual Explorer'}]}
    def prepare(*args, **kwargs):
        assert kwargs['include_windows'] is True
        Path(data['root']).mkdir(exist_ok=True)
        return deepcopy(data)
    monkeypatch.setattr(gui.service, 'prepare', prepare)
    def display(ready):
        entry.phase = 'window'; entry.dialog = Widget()
    monkeypatch.setattr(entry, '_show_windows', display)
    monkeypatch.setattr(gui.service, 'select_window', lambda root, index: deepcopy(data['windows'][index]))
    assert entry.start(include_windows=True)
    work(entry, 'prepare'); entry.poll()
    return data


def test_mixed_window_requires_explicit_choice_then_reuses_office_scope(entry, monkeypatch):
    data = window_phase(entry, monkeypatch)
    assert entry.phase == 'window' and entry.window_index is None
    assert not entry.test.calls['selector'] and not DeferredThread.pending
    prior = entry.dialog
    entry._accept_window(data, 0)
    assert prior.destroy_calls == 1 and entry.window_index == 0 and entry.phase == 'scope'
    assert len(entry.test.calls['selector']) == 1
    calls = []
    monkeypatch.setattr(gui.service, 'run', lambda *a, **k: calls.append(k) or {})
    entry._choose({'scope':[{'locations':[{'paragraph_index':1}]}]})
    work(entry, 'run')
    assert calls[0]['window_index'] == 0


@pytest.mark.parametrize('failure', ['bool_index', 'out_of_range', 'source_changed', 'catalog_changed'])
def test_mixed_window_refuses_changed_or_invalid_approval(entry, monkeypatch, failure):
    data = window_phase(entry, monkeypatch)
    if failure == 'source_changed': entry.test.context['binding'] = {'different': True}
    if failure == 'catalog_changed': data['windows'][0]['hwnd'] += 1
    monkeypatch.setattr(gui.service, 'select_window', lambda *a: {'hwnd':91,'pid':22,'title':'One actual Explorer'})
    entry._accept_window(data, True if failure == 'bool_index' else 2 if failure == 'out_of_range' else 0)
    assert entry.stopped.is_set() and entry.phase == 'idle' and not entry.test.busy[0]
    assert not DeferredThread.pending and not entry.test.calls['selector']


def test_cancel_window_scope_does_not_dispatch_or_leave_busy(entry, monkeypatch):
    window_phase(entry, monkeypatch)
    prior = entry.dialog
    entry.cancel()
    assert prior.destroy_calls == 1 and entry.phase == 'idle' and not entry.test.busy[0]
    assert not DeferredThread.pending


@pytest.mark.parametrize('desktop', [None, {}, {'blocked':'unknown'}, {'blocked':None,'ok':True}])
def test_mixed_delivery_rejects_missing_or_unknown_desktop_receipts(entry, desktop):
    checked = ticket(entry)
    checked.update(mode='dsh-gui-mixed', desktop=desktop)
    if desktop and desktop.get('ok'): checked['inspect_error'] = 'invalid evidence'
    entry._deliver(checked)
    assert not DeferredThread.pending and not entry.test.calls['apply']
    assert not entry.test.busy[0]


@pytest.mark.parametrize('error', ['blocked', 'inspect_error'])
def test_desktop_failure_blocks_delivery_even_if_summary_mode_is_wrong(entry, error):
    checked = ticket(entry)
    checked.update(mode='dsh-gui-office', desktop={'blocked': 'unknown' if error == 'blocked' else None})
    if error == 'inspect_error': checked['inspect_error'] = 'evidence invalid'
    entry._deliver(checked)
    assert not DeferredThread.pending and not entry.test.calls['apply']
    assert not entry.test.busy[0]


@pytest.mark.parametrize('change_source', [False, True])
def test_restore_inspects_only_and_cas_preserves_draft_or_rejects_new_source(entry, monkeypatch, change_source):
    base = entry.test.tmp / 'saved'
    root = base / ('1' * 12); root.mkdir(parents=True)
    write_new(root / 'result.json', {'status': 'finished'})
    checked = ticket(entry)
    (entry.last_root / 'gui-ticket.json').replace(root / 'gui-ticket.json')
    monkeypatch.setattr(gui.service, 'BASE', base)
    monkeypatch.setattr(gui.service, 'run', lambda *a, **k: pytest.fail('restore ran task/model'))
    def inspect(root):
        assert entry.test.worker[0]
        entry.test.calls['inspect'].append(root)
        return checked
    monkeypatch.setattr(gui.service, 'inspect', inspect)
    assert entry.restore()
    # Both changes happen after restore starts, before its inspection completes.
    entry.test.workspace['payload']['draft'] = '恢复时的新草稿'
    entry.test.workspace['revision']['draft'] = 2
    if change_source: entry.test.workspace['binding'] = {'sources': 'another selected source'}
    work(entry, 'restore'); entry.poll()
    assert entry.test.calls['inspect'] == [root]
    if change_source:
        assert not entry.test.calls['apply'] and not entry.test.calls['verify']
        assert not entry.test.busy[0]
        return
    work(entry, 'delivery'); entry.poll()
    assert entry.test.calls['apply'][0]['verified']['draft'] == '恢复时的新草稿'


def resumable_entry(entry, monkeypatch):
    checked = ticket(entry)
    base = entry.test.tmp / 'resume-base'
    root = base / ('2' * 12); root.mkdir(parents=True)
    write_new(root / 'run-started.json', {'scope_sha256': 'existing'})
    write_new(root / 'gui-ticket.json', gui.read_record(entry.last_root / 'gui-ticket.json'))
    data = {**checked, 'root':str(root), 'token':'reviewed-resume-token',
            'instruction':'继续原来的任务', 'windows':[],
            'completed_summary':{'office_targets':[], 'desktop_stages':[{'number':1,'instruction':'已选中说明文件'}]},
            'remaining_limits':{'model_calls':4,'seconds':450.,'office_batches':4,'desktop_actions':5}}
    monkeypatch.setattr(gui.service, 'BASE', base)
    def preview(path):
        assert entry.test.worker[0] and path == root
        return deepcopy(data)
    calls = []
    def resume(*args, **kwargs):
        assert entry.test.worker[0]
        calls.append((args,kwargs)); return {'status':'stopped'}
    monkeypatch.setattr(gui.service, 'preview_resume', preview, raising=False)
    monkeypatch.setattr(gui.service, 'resume', resume, raising=False)
    buttons = install_fake_tk(monkeypatch)
    return data, root, calls, buttons


def test_resume_requires_new_explicit_approval_and_keeps_current_draft(entry, monkeypatch):
    data, root, calls, buttons = resumable_entry(entry, monkeypatch)
    assert entry.continue_latest()
    work(entry,'preview_resume'); entry.poll()
    assert entry.phase == 'resume_scope' and not calls and not DeferredThread.pending
    entry.test.workspace['payload']['draft'] = '用户正在准备下一项任务'
    entry.test.workspace['revision']['draft'] += 1
    buttons['确认继续未完成步骤']()
    work(entry,'run'); entry.poll()
    assert len(calls)==1 and calls[0][0][0] == root
    assert calls[0][1]['approval'] == data['token']
    assert entry.test.workspace['payload']['draft'] == '用户正在准备下一项任务'
    assert entry.phase == 'idle' and not entry.test.busy[0]


@pytest.mark.parametrize('phase', ['before_preview','before_approval'])
def test_resume_source_change_prevents_dispatch(entry, monkeypatch, phase):
    _, _, calls, buttons = resumable_entry(entry, monkeypatch)
    assert entry.continue_latest()
    if phase == 'before_preview': entry.test.workspace['payload']['records'] = []
    work(entry,'preview_resume'); entry.poll()
    if phase == 'before_approval':
        entry.test.context['binding'] = {'source':'other'}
        buttons['确认继续未完成步骤']()
    assert not calls and not DeferredThread.pending and not entry.test.busy[0]


def test_resume_cancel_does_not_dispatch_or_leave_busy(entry, monkeypatch):
    _, _, calls, buttons = resumable_entry(entry, monkeypatch)
    assert entry.continue_latest()
    work(entry,'preview_resume'); entry.poll()
    buttons['取消']()
    assert not calls and not DeferredThread.pending and not entry.test.busy[0]


def test_resume_latest_unsettled_root_does_not_fall_back_to_older_task(entry, monkeypatch):
    _, root, calls, _ = resumable_entry(entry, monkeypatch)
    later = root.parent / ('3'*12); later.mkdir()
    write_new(later / 'run-started.json', {'later':'missing result'})
    import os
    stamp = (root/'run-started.json').stat().st_mtime_ns + 1_000_000
    os.utime(later/'run-started.json', ns=(stamp,stamp))
    observed = []
    def reject(path):
        observed.append(path); raise ComputerError('dsh_resume_result_missing')
    monkeypatch.setattr(gui.service,'preview_resume',reject)
    assert entry.continue_latest()
    work(entry,'preview_resume'); entry.poll()
    assert observed == [later] and not calls and not DeferredThread.pending
    assert not entry.test.busy[0]


def test_resume_bad_preview_cancels_before_approval(entry, monkeypatch):
    _, _, calls, _ = resumable_entry(entry, monkeypatch)
    monkeypatch.setattr(gui.service,'preview_resume',lambda root: {})
    assert entry.continue_latest()
    work(entry,'preview_resume'); entry.poll()
    assert entry.stopped.is_set() and not calls and not DeferredThread.pending
    assert not entry.test.busy[0]


@pytest.mark.parametrize('failure', ['context','dialog'])
def test_resume_approval_callback_error_releases_busy_without_dispatch(entry, monkeypatch, failure):
    _, _, calls, buttons = resumable_entry(entry, monkeypatch)
    assert entry.continue_latest()
    work(entry,'preview_resume'); entry.poll()
    def broken(*args): raise RuntimeError('unavailable UI context')
    if failure == 'context': monkeypatch.setattr(entry,'workspace_context',broken)
    else: monkeypatch.setattr(entry.dialog,'destroy',broken)
    buttons['确认继续未完成步骤']()
    assert not calls and not DeferredThread.pending and not entry.test.busy[0]
