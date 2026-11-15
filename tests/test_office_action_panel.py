from copy import deepcopy
import json
from pathlib import Path

import pytest

from agent_service import office_action_panel as mod
from agent_service import model, office_handoff, office_action_native


class Text:
    def __init__(self, value=''): self.value = value
    def get(self, *args): return self.value
    def delete(self, *args): self.value = ''
    def insert(self, where, value): self.value = value


class Label:
    def set(self, value): self.value = value


class Root:
    def after(self, *args): pass


class Dialog:
    def winfo_exists(self): return True


def test_restore_does_not_reuse_another_tasks_submission(panel, monkeypatch):
    panel.submitted_instruction = 'previous completed'
    panel.submitted_workspace = {'revision': 3}
    panel.submitted_ticket = {'revision': 2, 'text': 'previous completed'}
    monkeypatch.setattr(mod.batch, 'inspect', lambda *args: {'state': 'complete'})
    assert panel.restore('other-task')
    assert panel.submitted_instruction is panel.submitted_workspace is panel.submitted_ticket is None


def test_same_text_retyped_before_next_delivery_is_not_cleared(panel):
    from types import SimpleNamespace
    panel.instruction.value = 'previous completed'
    panel.submitted_instruction = 'previous completed'
    panel.submitted_ticket = {'revision': 1, 'text': 'previous completed'}
    panel.instruction_draft = SimpleNamespace(unchanged=lambda ticket: False)
    panel.messages.put(({'next_sources': [], 'parent_batch': 'previous'}, None))
    panel.poll()
    assert panel.instruction.value == 'previous completed'


@pytest.fixture
def panel(monkeypatch, tmp_path):
    context = {'records':[{'path':str(tmp_path / 'old.xlsx'), 'sha256':'a'*64}], 'instruction':'first draft'}
    statuses = []
    monkeypatch.setattr(mod, 'BASE', tmp_path)
    monkeypatch.setattr(mod.OfficeActionPanel, '_show', lambda self: None)
    monkeypatch.setattr(mod.OfficeActionPanel, 'render', lambda self: None)
    monkeypatch.setattr(office_handoff, 'select_outputs', lambda records: records)
    monkeypatch.setattr(model, 'CloudClient', lambda **kwargs: object())
    instance = mod.OfficeActionPanel(root=Root(), context=lambda:context, busy=lambda:False,
                                     on_busy=lambda value:None, status=statuses.append)
    instance.dialog, instance.instruction, instance.label = Dialog(), Text(), Label()
    def launch(operation):
        try: instance.messages.put((operation(), None))
        except Exception as exc: instance.messages.put((None, str(exc)))
        return True
    instance._launch = launch
    instance._test = {'context':context, 'statuses':statuses, 'tmp':tmp_path}
    return instance


def test_new_and_restore_preserve_active_draft(panel):
    panel.instruction.value = 'unsaved'
    assert not panel.new()
    assert not panel.restore('different')
    assert panel.instruction.value == 'unsaved'
    assert panel.task is None and panel.planning is None


def test_new_and_restore_preserve_existing_task(panel):
    panel.task = 'active'
    assert not panel.new()
    assert not panel.restore('other')
    assert panel.task == 'active'


def test_new_populates_only_empty_draft(panel):
    assert panel.new()
    assert panel.instruction.value == 'first draft'
    assert panel.sources[0]['id'] == 's1'
    assert not panel.new()
    assert panel.instruction.value == 'first draft'


def pending_config(panel, instruction='old'):
    root = panel._test['tmp'] / 'planning'
    root.mkdir()
    sources = [{'id':'s1','path':'C:/input.xlsx','sha256':'a'*64}]
    (root / 'config.json').write_text(json.dumps({'instruction':instruction, 'sources':sources}), encoding='utf-8')
    panel.planning, panel.sources, panel.instruction.value = str(root), sources, 'changed'
    return root


@pytest.mark.parametrize('state', ['clarify', 'unsupported'])
def test_changed_definitive_plan_creates_new_record(panel, monkeypatch, state):
    old = pending_config(panel)
    calls = []
    monkeypatch.setattr(mod.planner, 'inspect', lambda root: {'state':state})
    monkeypatch.setattr(mod.planner, 'create', lambda parent, instruction, sources, **kw: calls.append((instruction, sources, kw)) or {'root':'new-record'})
    monkeypatch.setattr(mod.planner, 'plan', lambda root, client: {'state':'clarify', 'reason':'more'})
    assert panel.plan()
    panel.poll()
    assert panel.planning == 'new-record' and old.is_dir()
    assert calls[0][0] == 'changed'


@pytest.mark.parametrize('state', ['pending', 'publication_pending', 'response_ready', 'ready'])
def test_changed_unknown_plan_never_creates_or_retries(panel, monkeypatch, state):
    old = pending_config(panel)
    monkeypatch.setattr(mod.planner, 'inspect', lambda root: {'state':state})
    monkeypatch.setattr(mod.planner, 'create', lambda *a, **k: pytest.fail('must not create'))
    monkeypatch.setattr(mod.planner, 'plan', lambda *a, **k: pytest.fail('must not retry'))
    assert panel.plan()
    panel.poll()
    assert panel.planning == str(old)
    assert panel.instruction.value == 'changed'
    assert 'office_planning_pending_draft_preserved' in panel.label.value


def test_next_task_keeps_draft_and_passes_parent_to_planner(panel, monkeypatch):
    outputs = [{'id':'s1','path':'C:/new.xlsx','sha256':'b'*64}]
    panel.task, panel.view, panel.submitted_instruction = 'parent', {'state':'complete'}, 'old submitted'
    panel.instruction.value = 'new draft typed while working'
    monkeypatch.setattr(office_action_native, 'NativeBackend', lambda **kw: object())
    monkeypatch.setattr(mod.batch, 'inspect', lambda root, driver: {'state':'complete','outputs':deepcopy(outputs)})
    assert panel.next_task()
    panel.poll()
    assert panel.instruction.value == 'new draft typed while working'
    assert panel.sources == outputs and panel.parent_batch == 'parent'
    calls = []
    monkeypatch.setattr(mod.planner, 'create', lambda parent, instruction, sources, **kw: calls.append((instruction, sources, kw)) or {'root':'planning2'})
    monkeypatch.setattr(mod.planner, 'plan', lambda root, client: {'state':'clarify','reason':'test'})
    assert panel.plan()
    panel.poll()
    assert calls[0] == ('new draft typed while working', outputs, {'parent_batch':'parent'})


def test_restore_uses_verified_cursor_and_marks_completed(panel, monkeypatch):
    root = panel._test['tmp'] / 'batch'
    root.mkdir()
    manifest = {'sources': [], 'steps':[
        {'source':'s1','op':'xlsx_sort','args':{'sheet':'Data','range':'A1:B3','key':'B','order':'ascending','header':True}},
        {'source':'s1','op':'xlsx_filter','args':{'sheet':'Data','range':'A1:B3','field':'A','value':'A'}}]}
    (root/'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    monkeypatch.setattr(office_action_native, 'NativeBackend', lambda **kw: object())
    monkeypatch.setattr(mod.batch, 'inspect', lambda path, driver: {'state':'ready', 'next_index':1, 'outputs':[]})
    assert panel.restore(str(root))
    panel.poll()
    assert panel.task == str(root) and panel.view['next_index'] == 1
    rendered = mod.display(panel.view, panel.manifest)
    assert rendered.count('已核验，不重做') == 1 and rendered.count('待执行') == 1


def test_worker_error_invalidates_visible_approval(panel):
    panel.task = 'owned-batch'
    panel.view = {'state':'review', 'manifest_sha256':'a'*64}
    panel.messages.put((None, 'batch_verification_failed'))
    panel.poll()
    assert panel.task == 'owned-batch'
    assert panel.view.get('state') not in {'review', 'ready', 'paused'}
