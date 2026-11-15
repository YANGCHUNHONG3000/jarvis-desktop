"""Submission/dispatch boundaries for the original native DSH Office tools."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from agent_service import dsh_native_tasks as tasks, dsh_native_office as office, dsh_trial


@pytest.fixture
def approval(tmp_path, monkeypatch):
    source = tmp_path / 'existing.docx'
    source.write_bytes(b'Original Office input identity; no native dispatch in this fixture.')
    monkeypatch.setattr(office.office.adapter, 'status', lambda *a: {'mode': 'stable', 'can_execute': True})
    monkeypatch.setattr(dsh_trial, 'protected_resources', lambda *a: ({}, []))
    scope = office.prepare_office('Change the selected paragraph.',
        [{'path': str(source), 'sha256': sha256(source.read_bytes()).hexdigest()}],
        [{'source_id': 'e1', 'locations': [{'at': {'paragraph_index': 0}}]}])
    return source, scope, tasks.NativeTaskStore(tmp_path / 'tasks')


def test_office_submission_uses_tools_not_plain_binary_input(approval):
    source, scope, store = approval
    record = store.prepare(scope['task'], input_paths=[source], office_scope=scope)
    assert record['inputs'] == []
    assert record['office_scope'] == scope
    assert record['office_prompt_version'] == 3
    assert '回执路径即有效成果' in (store._folder(record['id']) / 'task.txt').read_text(encoding='utf-8')
    assert (record['budget_version'], record['max_calls'], record['seconds']) == (2, 20, 600)
    assert 'office_observe' in (store._folder(record['id']) / 'task.txt').read_text(encoding='utf-8')
    assert store._submission(record['id']) == record


def test_original_office_prompt_remains_valid_without_version_field(approval):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    folder = store._folder(record['id'])
    record.pop('office_prompt_version')
    prompt = tasks._prompt(record['task'], record['inputs'], folder/'workspace', office_scope=scope)
    (folder/'task.txt').write_text(prompt, encoding='utf-8', newline='\n')
    record['task_file_sha256'] = sha256(prompt.encode()).hexdigest()
    (folder/'office-scope.json').write_text(json.dumps(office.frozen_scope(scope, prompt)), encoding='utf-8')
    (folder/'submission.json').write_text(json.dumps(record), encoding='utf-8')
    assert '新成果仅保存到 outputs/' in prompt
    assert store._submission(record['id']) == record


@pytest.mark.parametrize('field,value', [('seconds', 240), ('max_calls', 21), ('budget_version', 1)])
def test_office_budget_cannot_be_changed_before_claim(approval, field, value):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    path = store._folder(record['id']) / 'submission.json'
    changed = deepcopy(record); changed[field] = value
    path.write_text(json.dumps(changed), encoding='utf-8')
    with pytest.raises(ValueError, match='budget_binding'):
        store.execute(record['id'])
    assert not (path.parent / 'execution-claim.json').exists()


def test_office_frozen_prompt_tamper_rejects_before_dispatch(approval):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    path = store._folder(record['id']) / 'office-scope.json'
    frozen = json.loads(path.read_text(encoding='utf-8')); frozen['prompt_sha256'] = '0' * 64
    path.write_text(json.dumps(frozen), encoding='utf-8')
    with pytest.raises(ValueError, match='office_scope_binding'):
        store.execute(record['id'])
    assert not (path.parent / 'execution-claim.json').exists()


def test_changed_office_original_rejects_before_claim_and_process(approval, monkeypatch):
    source, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    source.write_bytes(b'changed after review')
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not start a process'))
    with pytest.raises(ValueError, match='source_changed'):
        store.execute(record['id'])
    assert not (store._folder(record['id']) / 'execution-claim.json').exists()


def test_old_unknown_office_resources_stop_new_task_before_folder(approval, monkeypatch):
    _, scope, store = approval
    def blocked(*args): raise ValueError('prior_office_unknown')
    monkeypatch.setattr(dsh_trial, 'protected_resources', blocked)
    with pytest.raises(ValueError, match='prior_office_unknown'):
        store.prepare(scope['task'], office_scope=scope)
    assert not store.base.exists()


@pytest.mark.parametrize('office_task', [True, False])
def test_office_scope_cannot_use_file_partial_qualification(approval, office_task):
    _, scope, store = approval
    record = store.prepare(scope['task'], **({'office_scope': scope} if office_task else {}))
    folder = store._folder(record['id']); root = folder / 'run'; root.mkdir()
    def put(path, value): path.write_text(json.dumps(value), encoding='utf-8')
    put(folder / 'execution-claim.json', {'id': record['id'], 'automatic_replay': False,
        'submission_sha256': sha256(tasks.encoded(record)).hexdigest()})
    put(folder / 'terminal.json', {'status': 'failed', 'artifacts': []})
    put(root / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False,
        'blocked': False, 'owned_process_tree_closed': True})
    put(root / 'profile-input.json', {'officeTools': office.TOOLS})
    with pytest.raises(ValueError, match='partial_(source_ineligible|file_only)'):
        tasks.inspect_partial_outputs(root)
