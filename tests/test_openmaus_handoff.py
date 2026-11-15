"""Offline handoff contracts; mocked native gates never certify a real trial."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from agent_service import adapter_development as development
from agent_service import local_skills, office_handoff, openmaus_dispatch as dispatch
from agent_service import openmaus_handoff as handoff, workspace_state
from test_openmaus_dispatch import prepared, returned_fixture, put


@pytest.fixture
def ready(prepared, monkeypatch):
    p = prepared
    gateway = returned_fixture(p)
    admitted = dispatch.admit(p.root, p.base, p.store, gateway)
    digest = admitted['proposals'][0]['digest']
    trial = p.base / ('task-' + uuid.uuid4().hex)
    artifacts = []
    for step, name in [('s1', 'spreadsheet.xlsx'), ('s2', 'document.docx')]:
        path = trial / 'workflow-offline-fixture' / step / name
        path.parent.mkdir(parents=True)
        path.write_bytes(b'offline fixture only; not a native Office artifact')
        artifacts.append({'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()})
    proposal = {'digest': digest, 'state': 'succeeded', 'trial_task': str(trial),
                'stages': dict.fromkeys(('offline', 'review', 'live', 'activation'), True),
                'artifacts': deepcopy(artifacts)}
    monkeypatch.setattr(development, 'inspect', lambda *_a, **_k: {'proposals': [deepcopy(proposal)]})
    calls = []

    def native_gate(task, base, candidate_digest):
        # Deliberate offline substitute: this test checks gate invocation/binding,
        # and does not persist success evidence or pretend native QA occurred.
        calls.append((task, base, candidate_digest))
        assert task == str(trial) and base == p.base

    monkeypatch.setattr(local_skills, '_verify_success', native_gate)

    def references(records, *, base):
        assert base == p.base
        for item in records:
            assert sha256(Path(item['path']).read_bytes()).hexdigest() == item['sha256']
        return [{'artifact': item['path'], 'sha256': item['sha256'], 'task_root': str(trial)} for item in records]

    monkeypatch.setattr(office_handoff, 'select_outputs', references)
    workspace = p.root.parent / 'workspace'
    draft = '  原有新草稿逐字保留\r\n下一项由用户决定。  '
    original = workspace_state.save(workspace, {'draft': draft, 'records': [], 'source': None}, None)
    return SimpleNamespace(p=p, digest=digest, trial=trial, artifacts=artifacts,
                           proposal=proposal, workspace=workspace, original=original, calls=calls)


def invoke(r, expected=None):
    p = r.p
    return handoff.handoff(p.root, p.base, p.store, r.workspace,
                           r.original['id'] if expected is None else expected)


def test_handoff_appends_snapshot_keeps_exact_draft_and_never_changes_job(ready):
    r, p = ready, ready.p
    old_snapshot = r.workspace / ('snapshot-' + r.original['id'] + '.json')
    old_bytes = old_snapshot.read_bytes()
    old_job = {path: path.read_bytes() for path in p.root.rglob('*') if path.is_file()}
    result = invoke(r)
    saved = workspace_state.load(r.workspace)
    assert saved['id'] == result['workspace_id'] != r.original['id']
    assert saved['payload'] == {'draft': r.original['payload']['draft'], 'records': r.artifacts, 'source': None}
    assert old_snapshot.read_bytes() == old_bytes
    assert all(path.read_bytes() == raw for path, raw in old_job.items())
    assert result['next_task_started'] is False and result['source'] is None
    assert len(list(r.workspace.glob('snapshot-*.json'))) == 2
    assert len(r.calls) == 1 and r.calls[0][0] == str(r.trial)
    # Repeating with the old expected id cannot overwrite or make another snapshot.
    with pytest.raises(workspace_state.WorkspaceError, match='workspace_conflict'):
        invoke(r)
    assert len(list(r.workspace.glob('snapshot-*.json'))) == 2


@pytest.mark.parametrize('gate', ['offline', 'review', 'live', 'activation'])
def test_handoff_requires_every_current_gate(ready, gate):
    r = ready
    r.proposal['stages'][gate] = False
    with pytest.raises(handoff.HandoffError, match='gates_incomplete'):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original and not r.calls


@pytest.mark.parametrize('state', ['failed', 'blocked', 'needs_review', 'not_started'])
def test_handoff_requires_successful_original_trial(ready, state):
    r = ready
    r.proposal['state'] = state
    with pytest.raises(handoff.HandoffError, match='gates_incomplete'):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original


def test_handoff_rechecks_real_native_gate_and_aborts_before_snapshot(ready, monkeypatch):
    r = ready
    def reject(*_):
        raise local_skills.SkillError('skill_native_receipt_missing')
    monkeypatch.setattr(local_skills, '_verify_success', reject)
    with pytest.raises(local_skills.SkillError, match='native_receipt_missing'):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original


@pytest.mark.parametrize('changed', ['source', 'admitted-job', 'admitted-candidate', 'proposal',
                                    'returned', 'gateway', 'response', 'ledger'])
def test_handoff_revalidates_original_admission_and_source(ready, changed):
    r, p = ready, ready.p
    if changed == 'source':
        p.source['sha256'] = 'e' * 64
    elif changed in ('admitted-job', 'admitted-candidate', 'proposal'):
        path = p.root / 'admitted.json'
        value = json.loads(path.read_text())
        value[{'admitted-job': 'job_sha256', 'admitted-candidate': 'candidate_sha256',
               'proposal': 'proposal_digest'}[changed]] = '0' * 64
        put(path, value)
    elif changed == 'returned':
        path = p.root / 'returned.json'
        value = json.loads(path.read_text())
        value['candidate']['effect'] += 'other requested effect'
        put(path, value)
    elif changed == 'gateway':
        path = p.gateway / 'started.json'
        value = json.loads(path.read_text())
        value['proof_kind'] = 'test_double'
        put(path, value)
    elif changed == 'response':
        path = p.gateway / 'call-01/response.json'
        path.write_bytes(path.read_bytes() + b' ')
    else:
        import sqlite3
        with sqlite3.connect(p.ledger.path) as db:
            db.execute('UPDATE reservations SET charge_micro=51')
    with pytest.raises((ValueError, OSError)):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original and not r.calls


@pytest.mark.parametrize('change', ['missing', 'duplicates', 'wrong-format'])
def test_handoff_requires_exact_word_and_excel_batch(ready, change):
    r = ready
    if change == 'missing':
        r.proposal['artifacts'].pop()
    elif change == 'duplicates':
        r.proposal['artifacts'][1] = deepcopy(r.proposal['artifacts'][0])
    else:
        r.proposal['artifacts'][1]['path'] += '.txt'
    with pytest.raises(handoff.HandoffError, match='requires_word_excel'):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original


def test_handoff_does_not_accept_other_task_artifact_owner(ready, monkeypatch):
    r = ready
    monkeypatch.setattr(office_handoff, 'select_outputs', lambda records, **_: [
        {'task_root': 'another-task'} for _ in records])
    with pytest.raises(handoff.HandoffError, match='artifact_owner_changed'):
        invoke(r)
    assert workspace_state.load(r.workspace) == r.original


def test_concurrent_new_workspace_draft_wins_cas(ready, monkeypatch):
    r = ready
    original_save = workspace_state.save
    competing = []
    def racing_save(store, payload, expected_id):
        competing.append(original_save(store, {'draft': '更新的用户草稿', 'records': [], 'source': None}, expected_id))
        return original_save(store, payload, expected_id)
    monkeypatch.setattr(workspace_state, 'save', racing_save)
    with pytest.raises(workspace_state.WorkspaceError, match='workspace_conflict'):
        invoke(r)
    assert workspace_state.load(r.workspace) == competing[0]
    assert len(list(r.workspace.glob('snapshot-*.json'))) == 2


def test_handoff_requires_previously_saved_workspace(prepared):
    p = prepared
    missing = p.root.parent / 'never-saved-workspace'
    with pytest.raises(handoff.HandoffError, match='saved_workspace_required'):
        handoff.handoff(p.root, p.base, p.store, missing, None)
    assert not missing.exists()
