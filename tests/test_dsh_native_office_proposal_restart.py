"""Restart reads suggestions or their one task; it never repeats a paid/effect call."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from agent_service import dsh_native_office_proposal as p
from agent_service.computer import ComputerError, read_record, write_new
from agent_service.office_scope import selection_from_indices
from test_dsh_native_office_proposal import Client, catalog, selected, begin


def native_record(bundle, *, task_id=None):
    task_id = task_id or uuid.uuid4().hex
    root = Path(bundle['record']).parents[3] / task_id
    root.mkdir()
    chosen = selection_from_indices(bundle['catalog'], bundle['indices'])
    scope = {'task': bundle['instruction'],
             'records': [{'path': s['path'], 'sha256': s['sha256']} for s in chosen['scope']],
             'scope': [{'source_id': f'e{i}', 'locations': [{'at': at} for at in s['locations']]}
                       for i, s in enumerate(chosen['scope'], 1)],
             'artifact_refs': chosen['artifact_refs'] or [None] * len(chosen['scope'])}
    value = {'id': task_id, 'task': bundle['instruction'], 'office_scope': scope,
             'status': 'prepared', 'metrics': {}}
    write_new(root / 'submission.json', value)
    return value, root


def no_model(*args, **kwargs):
    pytest.fail('restart must not call a model')


def test_reserved_address_is_saved_before_any_paid_attempt(tmp_path, catalog):
    record = p.reserve_proposal(tmp_path / 'native')
    assert not Path(record).exists()
    reservation = read_record(Path(record).parent.parent / 'scope-reservation.json')
    assert reservation['record'] == record
    client = Client(selected)
    bundle = p.propose(tmp_path / 'native', '修改Word预算段及Excel A1', catalog,
                       record=record, client=client)
    assert bundle['record'] == record and client.calls == 1
    with pytest.raises(ComputerError, match='already_started_no_retry'):
        p.propose(tmp_path / 'native', '修改Word预算段及Excel A1', catalog,
                  record=record, client=Client(no_model))


def test_record_must_belong_to_the_saved_store(tmp_path, catalog):
    record = p.reserve_proposal(tmp_path / 'one')
    with pytest.raises(ComputerError, match='record_invalid'):
        p.propose(tmp_path / 'another', '改A1', catalog, record=record, client=Client(no_model))


def test_unreserved_name_in_the_same_session_refused_before_model(tmp_path, catalog):
    original = Path(p.reserve_proposal(tmp_path / 'native'))
    with pytest.raises(ComputerError, match='record_invalid'):
        p.propose(tmp_path / 'native', '改A1', catalog,
                  record=original.parent / uuid.uuid4().hex, client=Client(no_model))


def test_unstarted_or_incomplete_record_never_restarts_model(tmp_path, catalog, monkeypatch):
    record = p.reserve_proposal(tmp_path / 'native')
    monkeypatch.setattr(p, 'model_json', no_model)
    with pytest.raises(ComputerError, match='recovery_incomplete_no_retry'):
        p.recover_proposal(record)


@pytest.mark.parametrize('kind', ['selection', 'clarify'])
def test_recovery_is_readonly_and_preserves_the_original_record(tmp_path, catalog, monkeypatch, kind):
    response = selected if kind == 'selection' else {
        'kind': 'clarify', 'issue': 'readonly', 'reason': '首段只读，请明确其他位置。'}
    bundle = begin(tmp_path, catalog, Client(response))
    before = {f: f.read_bytes() for f in Path(bundle['record']).iterdir()}
    monkeypatch.setattr(p, 'model_json', no_model)
    monkeypatch.setattr('agent_service.office_edit.snapshot_edit_source', no_model)
    assert p.recover_proposal(bundle['record']) == bundle
    assert all(f.read_bytes() == value for f, value in before.items())


def test_parent_pointer_follows_successful_answer_without_recapture(tmp_path, catalog, monkeypatch):
    first = begin(tmp_path, catalog, Client({'kind': 'clarify', 'issue': 'readonly', 'reason': '保留首段吗？'}))
    latest = p.continue_proposal(first['record'], '保留首段，改预算段及A1', client=Client(selected))
    calls = []
    original = p._check_sources
    monkeypatch.setattr(p, '_check_sources', lambda c: calls.append(True) or original(c))
    monkeypatch.setattr(p, 'model_json', no_model)
    monkeypatch.setattr('agent_service.office_edit.snapshot_edit_source', no_model)
    assert p.recover_proposal(first['record']) == latest and len(calls) == 1
    assert latest['catalog'] == first['catalog'] and len(latest['answers']) == 1


@pytest.mark.parametrize('state', ['missing', 'failure'])
def test_answer_incomplete_never_falls_back_to_old_suggestion(tmp_path, catalog, state):
    first = begin(tmp_path, catalog, Client(selected))
    if state == 'missing':
        write_new(Path(first['record']) / 'answer-claim.json', {
            'answer': 'change the scope', 'child': str(Path(first['record']).parent / uuid.uuid4().hex),
            'parent_sha256': first['sha256']})
    else:
        def fail(context):
            raise ComputerError('model_response_unknown')
        with pytest.raises(ComputerError):
            p.continue_proposal(first['record'], 'change the scope', client=Client(fail))
    with pytest.raises(ComputerError, match='recovery_incomplete_no_retry'):
        p.recover_proposal(first['record'])


def test_claim_cannot_redirect_to_an_unrelated_root_in_the_same_session(tmp_path, catalog):
    first = begin(tmp_path, catalog, Client(selected))
    other = p._run(p.ComputerSession(first['session']), 'unrelated scope', catalog,
                   original='unrelated scope', answers=[], client=Client(selected))
    write_new(Path(first['record']) / 'answer-claim.json', {
        'answer': 'new answer', 'child': other['record'], 'parent_sha256': first['sha256']})
    with pytest.raises(ComputerError, match='parent_changed|unregistered'):
        p.recover_proposal(first['record'])


def test_legacy_loose_record_cannot_resurrect_a_previously_used_scope(tmp_path, catalog):
    bundle = begin(tmp_path, catalog, Client(selected))
    # Simulate an older completed journal without the new pre-paid reservation.
    (Path(bundle['session']) / 'scope-reservation.json').unlink()
    assert p.load_proposal(bundle['record']) == bundle  # historical read is kept
    with pytest.raises(ComputerError, match='unregistered_no_retry'):
        p.recover_proposal(bundle['record'])


def test_dispatched_suggestion_links_only_the_original_native_task(tmp_path, catalog, monkeypatch):
    bundle = begin(tmp_path, catalog, Client(selected))
    record, root = native_record(bundle)
    p.mark_proposal_dispatched(bundle['record'], record)
    monkeypatch.setattr(p, 'model_json', no_model)
    recovered = p.recover_proposal(bundle['record'])
    assert recovered == {'recovery': 'dispatched', 'task_id': record['id'],
                         'record': bundle['record'], 'instruction': bundle['instruction']}
    with pytest.raises(ComputerError, match='already_dispatched_no_retry'):
        p.mark_proposal_dispatched(bundle['record'], record)
    with pytest.raises(ComputerError, match='already_dispatched_no_retry'):
        p.continue_proposal(bundle['record'], 'try again', client=Client(no_model))
    assert read_record(root / 'submission.json') == record


@pytest.mark.parametrize('change', ['task', 'path', 'location', 'refs', 'id'])
def test_dispatch_cannot_bind_a_different_prepared_task(tmp_path, catalog, change):
    bundle = begin(tmp_path, catalog, Client(selected))
    record, root = native_record(bundle)
    if change == 'task': record['task'] = 'different instruction'
    elif change == 'path': record['office_scope']['records'][0]['path'] = str(tmp_path / 'wrong.docx')
    elif change == 'location': record['office_scope']['scope'][0]['locations'] = [{'at': {'paragraph_index': 0}}]
    elif change == 'refs': record['office_scope']['artifact_refs'][0] = {'fake': True}
    else: record['id'] = uuid.uuid4().hex
    (root / 'submission.json').write_text(json.dumps(record), encoding='utf-8')
    with pytest.raises(ComputerError, match='dispatch_changed'):
        p.mark_proposal_dispatched(bundle['record'], record)
    assert not (Path(bundle['record']) / 'dispatch-claim.json').exists()


def test_recovery_detects_changed_submission_after_claim(tmp_path, catalog):
    bundle = begin(tmp_path, catalog, Client(selected))
    record, root = native_record(bundle)
    p.mark_proposal_dispatched(bundle['record'], record)
    record['unexpected'] = 'changed'
    (root / 'submission.json').write_text(json.dumps(record), encoding='utf-8')
    with pytest.raises(ComputerError, match='dispatch_changed'):
        p.recover_proposal(bundle['record'])


def test_a_new_answer_prevents_dispatch_of_the_older_scope(tmp_path, catalog):
    bundle = begin(tmp_path, catalog, Client(selected))
    p.continue_proposal(bundle['record'], 'clarify current scope', client=Client(selected))
    record, _ = native_record(bundle)
    with pytest.raises(ComputerError, match='newer_answer_exists'):
        p.mark_proposal_dispatched(bundle['record'], record)


def test_child_of_a_consumed_parent_is_never_an_active_suggestion(tmp_path, catalog):
    bundle = begin(tmp_path, catalog, Client(selected))
    child = p.continue_proposal(bundle['record'], 'clarify', client=Client(selected))
    write_new(Path(bundle['record']) / 'dispatch-claim.json', {'corrupt': 'fork'})
    with pytest.raises(ComputerError, match='parent_already_dispatched_no_retry'):
        p.recover_proposal(child['record'])


def test_real_cross_process_decision_lock_prevents_answer_or_dispatch(tmp_path, catalog):
    bundle = begin(tmp_path, catalog, Client(selected))
    record, _ = native_record(bundle)
    root = Path(bundle['record'])
    with p._decision(root):
        pass
    lease = root / 'decision.lease'
    before = (lease.read_bytes(), lease.stat().st_mtime_ns)
    code = '''import sys
from pathlib import Path
from agent_service.run_lifecycle import _lock,_unlock
with Path(sys.argv[1]).open("r+b") as f:
 _lock(f)
 print("locked",flush=True)
 sys.stdin.readline()
 _unlock(f)
'''
    process = subprocess.Popen([sys.executable, '-c', code, str(lease)],
                               cwd=Path(__file__).resolve().parents[1],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True)
    try:
        assert process.stdout.readline().strip() == 'locked'
        with pytest.raises(ComputerError, match='decision_busy_no_retry'):
            p.mark_proposal_dispatched(bundle['record'], record)
        with pytest.raises(ComputerError, match='decision_busy_no_retry'):
            p.continue_proposal(bundle['record'], 'new answer', client=Client(no_model))
        assert not (root / 'answer-claim.json').exists() and not (root / 'dispatch-claim.json').exists()
    finally:
        _, err = process.communicate('\n', timeout=10)
    assert process.returncode == 0, err
    assert before == (lease.read_bytes(), lease.stat().st_mtime_ns)


@pytest.mark.parametrize('dispatched', [False, True])
def test_new_python_process_recovers_with_no_model_or_executor(tmp_path, catalog, dispatched):
    bundle = begin(tmp_path, catalog, Client(selected))
    if dispatched:
        record, _ = native_record(bundle)
        p.mark_proposal_dispatched(bundle['record'], record)
    code = '''import json,sys
from agent_service.model import CloudClient
from agent_service.dsh_native_tasks import NativeTaskStore
from agent_service.dsh_native_office_proposal import recover_proposal
def no(*a,**k): raise AssertionError("restart effect/model forbidden")
CloudClient.complete=CloudClient.complete_chat=no
NativeTaskStore.execute=no
print(json.dumps(recover_proposal(sys.argv[1]),ensure_ascii=False))
'''
    result = subprocess.run([sys.executable, '-c', code, bundle['record']],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True,
                            text=True, encoding='utf-8', timeout=20,
                            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value.get('recovery') == ('dispatched' if dispatched else None)
    assert value['record'] == bundle['record']
