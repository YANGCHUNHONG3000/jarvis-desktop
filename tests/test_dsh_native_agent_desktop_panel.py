"""Native-panel opt-in and continuation contracts with fake Tk; no desktop/model."""
from copy import deepcopy
from pathlib import Path
import queue
import threading
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_panel as ui
from agent_service import dsh_native_agent_desktop_panel as ad


class Variable:
    def __init__(self, value='', **kwargs):
        self.value = value
    def get(self):
        return self.value
    def set(self, value):
        self.value = value


class Widget:
    created = []
    def __init__(self, parent=None, **kwargs):
        self.parent, self.children, self.options = parent, [], {'state': 'normal', **kwargs}
        self.text = ''
        self.destroyed = False
        if isinstance(parent, Widget):
            parent.children.append(self)
        self.created.append(self)
    def __getitem__(self, key):
        return self.options[key]
    def configure(self, **kwargs):
        self.options.update(kwargs)
    def pack(self, **kwargs):
        pass
    def pack_forget(self):
        pass
    def title(self, text):
        self.options['title'] = text
    def geometry(self, text):
        self.options['geometry'] = text
    def transient(self, parent):
        pass
    def protocol(self, *args):
        pass
    def grab_set(self):
        pass
    def lift(self):
        pass
    def bind(self, *args):
        pass
    def winfo_children(self):
        return list(self.children)
    def destroy(self):
        self.destroyed = True
        if isinstance(self.parent, Widget) and self in self.parent.children:
            self.parent.children.remove(self)
    def after(self, *args):
        return 'fake-after'
    def after_cancel(self, value):
        pass
    def replace(self, start, end, value):
        self.text = value
    def insert(self, start, value):
        self.text += value


class Listbox(Widget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.indexes, self.items = (), []
    def curselection(self):
        return self.indexes
    def delete(self, *args):
        self.items.clear()
    def insert(self, start, value):
        self.items.append(value)


class Draft:
    def __init__(self, text='Check approved window'):
        self.text, self.revision = text, 0
    def snapshot(self):
        return {'text': self.text, 'revision': self.revision}
    def unchanged(self, ticket):
        return ticket == self.snapshot()
    def adopt(self, text):
        self.text, self.revision = text, self.revision + 1
        return self.snapshot()
    def complete(self, ticket):
        if self.unchanged(ticket):
            self.adopt('')
    def close(self):
        pass


class DeferredThread:
    pending = []
    def __init__(self, *, target, **kwargs):
        self.target = target
    def start(self):
        self.pending.append(self.target)


class Store:
    def __init__(self, base):
        self.base, self.calls, self.tasks = base, [], {}
    def prepare(self, task, **kwargs):
        self.calls.append(('prepare', task, deepcopy(kwargs)))
        record = {'id': 'fresh-1', 'task': task, 'status': 'prepared', 'artifacts': [],
                  'run_root': str(self.base / 'fresh-1/run'), **deepcopy(kwargs)}
        self.tasks[record['id']] = record
        return deepcopy(record)
    def execute(self, task_id, stop_event=None):
        self.calls.append(('execute', task_id))
        record = deepcopy(self.tasks[task_id])
        record.update(status='execution_completed', artifacts=[{'path': str(self.base / 'output.txt'), 'sha256': 'a' * 64}])
        return record
    def pause_agent_desktop(self, task_id):
        self.calls.append(('pause', task_id))
    def prepare_agent_desktop_resume(self, task_id):
        self.calls.append(('prepare_resume', task_id))
        record = deepcopy(self.tasks[task_id])
        record.update(id='child-1', status='prepared', resume_available=False)
        self.tasks[record['id']] = record
        return record


class Scope:
    def __init__(self):
        self.choice = {'sites': '', 'windows': []}
        self.sites, self.web_interaction, self.applied = Variable(), Variable(False), Variable()
    def selection(self):
        return deepcopy(self.choice)
    def controls(self, ready):
        pass
    def submitted(self, choice):
        self.choice = {'sites': '', 'windows': []}
    def set_windows(self, windows):
        self.choice['windows'] = list(windows)


def explorer(id='w1'):
    return {'id': id, 'title': 'Explorer approved', 'app_name': 'explorer.exe', 'pid': 123,
            'process_instance': 'p1', 'visible': True, 'minimized': False}


def wps(id='w2'):
    return {**explorer(id), 'title': 'WPS approved', 'app_name': 'wps.exe', 'pid': 456, 'process_instance': 'p2'}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    Widget.created = []
    for name in ('Frame', 'Button', 'Label', 'Entry', 'LabelFrame', 'Combobox'):
        monkeypatch.setattr(ad.ttk, name, Widget)
    for name in ('StringVar', 'BooleanVar'):
        monkeypatch.setattr(ad.tk, name, Variable)
    monkeypatch.setattr(ad.tk, 'Toplevel', Widget)
    monkeypatch.setattr(ad.tk, 'Text', Widget)
    monkeypatch.setattr(ad.tk, 'Listbox', Listbox)
    monkeypatch.setattr(ad.tk, 'Tk', lambda: pytest.fail('real Tk root must not be created'))
    monkeypatch.setattr(ui.threading, 'Thread', DeferredThread)
    DeferredThread.pending = []
    p = ui.NativeDSHPanel.__new__(ui.NativeDSHPanel)
    p.store, p.window = Store(tmp_path), Widget()
    p.running = p.closed = p.closing = p.save_error = False
    p.busy = lambda: False
    p.on_busy = lambda value: None
    p.messages, p.stop_event = queue.Queue(), threading.Event()
    p.source_run, p.inputs, p.source_kind, p.source_artifacts = None, [], 'completed', []
    p.record = p.current_id = p.office_scope = p.pending_handoff = p.handoff = p.deferred_handoff = None
    p.office_proposal_inflight = None
    p.restore_inspection, p.handoff_backup = False, ''
    p.draft, p.status, p.source_label, p.detail = Draft(), Variable(), Variable(), Widget()
    p.scope_controls = Scope()
    def office_reset():
        p.office_scope = None
    p.office_controls = SimpleNamespace(button=Widget(), proposal_button=Widget(),
        proposals=SimpleNamespace(state=lambda: None, retire_restart=lambda: None),
        reset=office_reset, poll=lambda: None, cancel=lambda: None, current=lambda: True)
    for name in ('start_button', 'input_button', 'import_button', 'clear_button', 'stop_button', 'carry_button',
                 'partial_button', 'capture_button', 'history', 'adopt_button', 'retain_button', 'handoff_frame'):
        setattr(p, name, Widget())
    p.save = lambda: True
    p.refresh_history = lambda: None
    p._source_text = lambda: None
    p._handoff_preview = lambda text: None
    p.handoff_is_current = lambda context: True
    p.on_submitted = p.on_completed = p.on_source_changed = lambda *args: None
    p.factories = []
    def discover():
        p.factories.append(('discover',))
        return [explorer(), wps()]
    def prepare(task, windows, document_paths=None):
        p.factories.append(('scope', task, deepcopy(windows), deepcopy(document_paths)))
        return {'schema': 1, 'task': task, 'windows': deepcopy(windows), 'document_paths': deepcopy(document_paths)}
    p.agent_desktop_controls = ad.NativeAgentDesktopControls(p, Widget(), discover_factory=discover, scope_factory=prepare)
    yield p
    DeferredThread.pending = []


def finish(panel):
    DeferredThread.pending.pop(0)()
    panel.poll()


def approve(panel, windows=None, document_paths=None):
    controls = panel.agent_desktop_controls
    controls.ticket, controls.anchor = panel.draft.snapshot(), controls.binding()
    controls.approved = {'windows': windows or [explorer()], 'document_paths': document_paths or {}}


def test_default_controls_do_not_scan_or_inherit_permissions(panel):
    assert panel.factories == [] and not DeferredThread.pending
    assert panel.agent_desktop_controls.selection() is None
    assert '默认关闭' in panel.agent_desktop_controls.label.get()
    assert 'agent_desktop' not in str(panel._state_payload())


def test_consumed_approval_keeps_running_scope_visible_without_granting_next_task(panel):
    controls = panel.agent_desktop_controls
    approve(panel)
    panel.running = True
    controls.prepared({'id': 'running', 'agent_desktop_scope': {
        'windows': [explorer()], 'capability_profile': {'execution_mode': 'background_required'}}})
    controls.reset()
    assert controls.selection() is None
    assert '正在执行：background_required' in controls.label.get()
    assert 'Explorer approved' in controls.label.get()
    assert '不授予下一任务' in controls.label.get()
    controls.prepared({})
    assert controls.active_task is None
    assert '执行已结束' in controls.label.get()


def test_scope_choice_defaults_to_strict_background_and_requires_valid_mode(panel):
    controls = panel.agent_desktop_controls
    assert controls.choose()
    finish(panel)
    controls.window_list.indexes = (0,)
    assert controls.execution_mode.get() == 'background_required'
    controls.execution_mode.set('invented_background_guarantee')
    assert controls.accept_selection() is False
    assert controls.approved is None and not panel.store.calls
    controls.execution_mode.set('foreground_allowed')
    assert controls.accept_selection()
    assert controls.selection()['observation_profile'] == 'owned-menu-v1'
    assert controls.selection()['execution_mode'] == 'foreground_allowed'


def test_selector_is_lazy_and_filters_unapproved_or_minimized_apps(panel):
    c = panel.agent_desktop_controls
    assert c.choose()
    assert panel.factories == [] and not panel.store.calls
    finish(panel)
    assert panel.factories == [('discover',)]
    c.show_windows([explorer(), wps(), {**explorer('hidden'), 'visible': False},
                    {**explorer('mini'), 'minimized': True}, {**explorer('browser'), 'app_name': 'chrome.exe'}])
    assert [w['id'] for w in c.available] == ['w1', 'w2']
    assert c.selection() is None and not panel.store.calls


@pytest.mark.parametrize('choice,office', [({'sites': 'https://example.com', 'windows': []}, None),
    ({'sites': '', 'windows': [explorer()]}, None), ({'sites': '', 'windows': []}, {'approved': True})])
def test_old_scopes_are_preserved_and_block_selector_without_scanning(panel, choice, office):
    panel.scope_controls.choice, panel.office_scope = deepcopy(choice), deepcopy(office)
    assert panel.agent_desktop_controls.choose() is False
    assert panel.scope_controls.selection() == choice and panel.office_scope == office
    assert not DeferredThread.pending and not panel.factories


def test_selector_requires_current_draft_one_or_two_windows_and_wps_document(panel, tmp_path):
    c = panel.agent_desktop_controls
    c.choose(); finish(panel)
    c.window_list.indexes = ()
    assert not c.accept_selection()
    c.window_list.indexes = (0, 1, 0)
    assert not c.accept_selection()
    c.window_list.indexes = (0, 1)
    c.update_documents()
    assert not c.accept_selection()
    c.document_vars['w2'].set('relative.docx')
    assert not c.accept_selection()
    c.document_vars['w2'].set(str(tmp_path / 'approved.docx'))
    assert c.accept_selection()
    assert c.selection()['document_paths'] == {'w2': str(tmp_path / 'approved.docx')}
    assert panel.factories == [('discover',)] and not panel.store.calls


def test_ad_submit_prepares_exact_scope_in_original_worker_and_consumes_permission(panel):
    approve(panel)
    original = panel.draft.snapshot()['text']
    assert panel.start()
    assert panel.agent_desktop_controls.selection() is None and not panel.store.calls
    panel.draft.adopt('new draft while first task is running')
    finish(panel)
    assert panel.factories == [('scope', original, [explorer()], {})]
    prepared = panel.store.calls[0]
    assert prepared[0] == 'prepare' and prepared[2]['agent_desktop_scope']['windows'] == [explorer()]
    assert 'scope' not in prepared[2] and 'office_scope' not in prepared[2]
    assert panel.store.calls[1] == ('execute', 'fresh-1')
    assert panel.draft.snapshot()['text'] == 'new draft while first task is running'
    assert panel.source_run == Path(panel.record['run_root'])


def test_ad_and_old_scopes_refuse_before_worker_without_silent_permission_drop(panel):
    approve(panel)
    panel.scope_controls.choice = {'sites': '', 'windows': [explorer('old')]}
    assert not panel.start() and not DeferredThread.pending
    assert panel.agent_desktop_controls.selection() and panel.scope_controls.choice['windows']
    assert not panel.store.calls


def test_changed_draft_refuses_ad_submit_instead_of_silent_files_only_task(panel):
    approve(panel)
    panel.draft.adopt('edited request')
    assert not panel.start() and not DeferredThread.pending and not panel.store.calls
    assert panel.agent_desktop_controls.selection() is None


def test_main_handoff_clears_ad_approval_and_keeps_new_draft_on_conflict(panel):
    approve(panel)
    before = panel.draft.snapshot()['text']
    assert panel.offer_handoff('different main task', input_paths=[]) == 'conflict'
    assert panel.agent_desktop_controls.selection() is None
    assert panel.draft.snapshot()['text'] == before and not panel.store.calls


def test_pause_only_targets_current_ad_run_without_setting_stop_or_killing(panel):
    c = panel.agent_desktop_controls
    assert not c.pause()
    panel.running = True
    c.prepared({'id': 'legacy', 'status': 'running'})
    assert not c.pause()
    c.prepared({'id': 'active-ad', 'status': 'prepared', 'agent_desktop_scope': {'windows': [explorer()]}})
    assert c.pause() and not c.pause()
    assert panel.store.calls == [('pause', 'active-ad')]
    assert not panel.stop_event.is_set() and panel.running


def test_resume_requires_review_and_preserves_new_draft_and_verified_source_flow(panel):
    c = panel.agent_desktop_controls
    record = {'id': 'parent-ad', 'task': 'old approved task', 'status': 'paused', 'resume_available': True,
              'agent_desktop_scope': {'windows': [explorer()]}, 'artifacts': [], 'run_root': str(panel.store.base / 'parent/run')}
    panel.record = deepcopy(record)
    panel.store.tasks[record['id']] = deepcopy(record)
    panel.draft.adopt('fresh draft after pause')
    assert c.review_resume() and not panel.store.calls and not DeferredThread.pending
    preview = [widget for widget in Widget.created if 'old approved task' in widget.text]
    assert preview and 'w1' in preview[-1].text and 'p1' in preview[-1].text
    confirm = next(widget for widget in Widget.created if widget.options.get('text') == '确认续接原任务')
    confirm.options['command']()
    assert not panel.store.calls and len(DeferredThread.pending) == 1
    finish(panel)
    assert panel.store.calls == [('prepare_resume', 'parent-ad'), ('execute', 'child-1')]
    assert panel.draft.snapshot()['text'] == 'fresh draft after pause'
    assert panel.source_run == Path(panel.record['run_root'])
    assert panel.agent_desktop_controls.selection() is None


@pytest.mark.parametrize('status,available', [('running', True), ('unknown', True), ('failed', True), ('paused', False)])
def test_resume_unavailable_for_nonpaused_or_unverified_records(panel, status, available):
    panel.record = {'id': 'old', 'status': status, 'resume_available': available, 'agent_desktop_scope': {'windows': [explorer()]}}
    assert not panel.agent_desktop_controls.review_resume()
    assert not panel.agent_desktop_controls.resume('old')
    assert not panel.store.calls and not DeferredThread.pending


def test_history_display_shows_paused_message_metrics_and_original_scope_without_new_permission(panel):
    record = {'id': 'historic', 'task': 'original request', 'status': 'paused', 'resume_available': True,
              'agent_desktop_scope': {'windows': [explorer()], 'document_paths': {'w1': 'C:/approved.docx'}},
              'message': 'model_boundary_pause', 'metrics': {'api_calls': 1}, 'artifacts': []}
    panel._show(record)
    panel._controls()
    assert 'model_boundary_pause' in panel.detail.text and 'api_calls' in panel.detail.text
    assert 'C:/approved.docx' in panel.detail.text and 'w1' in panel.detail.text and 'p1' in panel.detail.text
    assert panel.agent_desktop_controls.resume_button['state'] == 'normal'
    assert panel.agent_desktop_controls.selection() is None and not panel.factories


def test_new_controls_after_restart_have_no_scope_even_with_paused_history(panel):
    approve(panel)
    panel.record = {'id': 'old', 'status': 'paused', 'resume_available': True, 'agent_desktop_scope': {'windows': [explorer()]}}
    assert 'agent_desktop' not in str(panel._state_payload())
    restored = ad.NativeAgentDesktopControls(panel, Widget(), discover_factory=lambda: pytest.fail('no restart discovery'))
    restored.controls(True)
    assert restored.selection() is None and restored.resume_button['state'] == 'normal'
