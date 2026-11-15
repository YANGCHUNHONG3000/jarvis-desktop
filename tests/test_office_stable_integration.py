"""Stable adapter integration bookkeeping; no UI, API, or native Office calls.

Release provenance and native evidence are verified separately. Here only the
release validator and native execution/proof boundary are substituted; candidate,
plan checks, store lease, numbered journals and readiness policy remain real.
"""
from types import SimpleNamespace

import pytest

from agent_service import office_edit_adapter as adapter
from agent_service import office_stable_release as stable
from agent_service import office_edit_adapter_panel as panel
from agent_service import computer_goal_panel as gui
from agent_service.computer import read_record, write_new
from agent_service.computer_goals import _save_goal
from test_office_edit_adapter import setup_plan, saved_fake_outcome
from test_mixed_tasks import office_setup, OfficeClient, mixed, ComputerError


@pytest.fixture
def released(tmp_path, monkeypatch):
    session, plan = setup_plan(tmp_path)
    store = tmp_path / 'adapters'
    candidate = adapter.ensure_candidate(store, session, plan, proposer='author')['candidate']
    root = store / candidate
    write_new(root / 'stable-request.json', {'qualification': 'inherited',
              'fixture': 'provenance checked separately'})
    write_new(root / 'stable-release.json', {'fixture': 'provenance checked separately'})
    monkeypatch.setattr(stable, 'validate', lambda root: {'source_candidate': 'f' * 64})
    monkeypatch.setattr(adapter, '_proof', lambda root, path, intent: read_record(path))
    monkeypatch.setattr(adapter, '_verified', lambda session, plan, outcome: {
        'plan_sha256': plan['sha256'], 'run': outcome['run'], 'artifacts': [],
        'artifacts_sha256': '0' * 64, 'evidence_sha256': '1' * 64})
    return session, plan, store, candidate


def outcome_runner(monkeypatch, *, ok=True, state='verified', code=None):
    def run(session, plan, *args):
        root = session.root / 'goals' / (plan['sha256'] + '.run')
        root.mkdir()
        value = {'ok': ok, 'state': state, 'run': str(root)}
        if code is not None:
            value['code'] = code
        write_new(root / 'outcome.json', value)
        return value
    monkeypatch.setattr(adapter, '_run', run)


def next_plan(session, plan, index):
    return _save_goal(session, {**{k: v for k, v in plan.items() if k != 'sha256'},
                               'prepared_at': plan['prepared_at'] + index / 100})


def test_production_execute_records_five_stable_runs_without_a_counter(released, monkeypatch):
    session, plan, store, candidate = released
    outcome_runner(monkeypatch)
    for index in range(5):
        current = next_plan(session, plan, index)
        assert adapter.execute(store, candidate, session, current,
                               approval=current['sha256'])['proof'] is not None
    state = adapter.status(store, candidate)
    assert state['mode'] == 'stable' and state['can_execute']
    assert state['used'] == 5 and state['remaining'] is None and state['enabled_total'] is None
    root = store / candidate
    assert len(adapter._active_records(root)) == 5
    assert not list(root.glob('activation-*.json'))
    assert not list(root.glob('trial-*.json'))


@pytest.mark.parametrize('state,code,reason', [
    ('partial', 'agent_paused', 'pending'),
    ('partial', 'native_failure', 'failure'),
])
def test_pending_or_failure_blocks_new_work_but_owned_resume_uses_same_slot(
        released, monkeypatch, state, code, reason):
    session, plan, store, candidate = released
    outcome_runner(monkeypatch, ok=False, state=state, code=code)
    adapter.execute(store, candidate, session, plan, approval=plan['sha256'])
    root = store / candidate
    before = {p.name: p.read_bytes() for p in root.glob('active-1-*.json')}
    blocked = adapter.status(store, candidate)
    assert not blocked['can_execute'] and blocked['blocked_reason'] == reason
    current = next_plan(session, plan, 2)
    with pytest.raises(adapter.AdapterError, match='stable_' + reason):
        adapter.execute(store, candidate, session, current, approval=current['sha256'])
    assert not (root / 'active-2-intent.json').exists()
    child = _save_goal(session, {**{k: v for k, v in plan.items() if k != 'sha256'},
        'prepared_at': plan['prepared_at'] + .03,
        'recovery': {'parent_run': str(session.root / 'goals' / (plan['sha256'] + '.run'))}})
    assert adapter.owns_recovery(store, session, child)['index'] == 1
    outcome_runner(monkeypatch)
    assert adapter.resume(store, candidate, session, child, approval=child['sha256'])['proof']
    assert all((root / name).read_bytes() == data for name, data in before.items())
    after = adapter.status(store, candidate)
    assert after['used'] == 1 and not after['pending']
    assert after['can_execute'] == (reason == 'pending')
    assert after['failed'] == (reason == 'failure')
    # Reconstructing the candidate state from disk must retain old failures.
    assert stable.status(root)['can_execute'] == after['can_execute']


def test_unknown_outcome_cannot_dispatch_another_run(released, monkeypatch):
    session, plan, store, candidate = released
    outcome_runner(monkeypatch, ok=False, state='unknown', code='goal_cancelled')
    adapter.execute(store, candidate, session, plan, approval=plan['sha256'])
    assert adapter.status(store, candidate)['blocked_reason'] == 'failure'
    monkeypatch.setattr(adapter, '_run', lambda *a: pytest.fail('unknown effect replayed'))
    with pytest.raises(adapter.AdapterError, match='stable_failure'):
        current = next_plan(session, plan, 1)
        adapter.execute(store, candidate, session, current, approval=current['sha256'])


def test_legacy_activation_still_rejects_arbitrary_large_counter(tmp_path):
    session, plan = setup_plan(tmp_path)
    store = tmp_path / 'adapters'
    candidate = adapter.ensure_candidate(store, session, plan, proposer='author')['candidate']
    with pytest.raises(adapter.AdapterError, match='limit_invalid'):
        adapter.activate(store, candidate, runs=999999)
    assert adapter.status(store, candidate)['remaining'] == 0
    assert not adapter.status(store, candidate)['can_execute']


def test_legacy_three_run_limit_is_still_enforced(tmp_path, monkeypatch):
    session, plan = setup_plan(tmp_path)
    store = tmp_path / 'adapters'
    candidate = adapter.ensure_candidate(store, session, plan, proposer='author')['candidate']
    root = store / candidate
    adapter.offline(store, candidate)
    adapter.record_review(store, candidate, reviewer='independent', note='Fixture contract review')
    monkeypatch.setattr(adapter, '_proof', lambda root, path, intent: read_record(path))
    monkeypatch.setattr(adapter, '_verified', lambda session, plan, outcome: {
        'plan_sha256': plan['sha256'], 'run': outcome['run'],
        'kinds': ['document', 'spreadsheet']})
    trial_plan = {'sha256': 'f' * 64}
    outcome = saved_fake_outcome(session, trial_plan, ok=True, state='verified')
    proof = adapter._verified(session, trial_plan, outcome)
    write_new(root / 'trial-intent.json', {'candidate': candidate,
        'plan_sha256': trial_plan['sha256'], 'session_root': str(session.root)})
    write_new(root / 'trial-proof.json', proof)
    write_new(root / 'trial-result.json', {'plan_sha256': trial_plan['sha256'],
        'outcome': outcome, 'proof': proof})
    adapter.activate(store, candidate, runs=1)
    outcome_runner(monkeypatch)
    adapter.execute(store, candidate, session, plan, approval=plan['sha256'])
    adapter.activate(store, candidate, runs=3)
    for index in (1, 2):
        current = next_plan(session, plan, index)
        adapter.execute(store, candidate, session, current, approval=current['sha256'])
    state = adapter.status(store, candidate)
    assert state['enabled_total'] == 3 and state['used'] == 3 and state['remaining'] == 0
    current = next_plan(session, plan, 3)
    with pytest.raises(adapter.AdapterError, match='limit_reached'):
        adapter.execute(store, candidate, session, current, approval=current['sha256'])
    assert not (root / 'active-4-intent.json').exists()


@pytest.mark.parametrize('operation', ['prepare', 'adopt'])
def test_adoption_uses_stable_failure_gate_before_slot_or_request(
        released, monkeypatch, operation):
    session, plan, store, candidate = released
    outcome_runner(monkeypatch, ok=False, state='partial', code='native_failure')
    adapter.execute(store, candidate, session, plan, approval=plan['sha256'])
    proof = {'run': 'legacy-owned-run', 'evidence_sha256': 'a' * 64,
             'done': ['e1'], 'remaining': ['e2'], 'artifacts': []}
    monkeypatch.setattr(adapter, '_adoption_parent', lambda *a: (plan, proof))
    request = {'session_root': str(session.root), 'origin_plan_sha256': plan['sha256'],
               'parent_run': proof['run'], 'parent_evidence_sha256': proof['evidence_sha256'],
               'completed_edits': proof['done'], 'remaining_edits': proof['remaining'],
               'artifacts': []}
    monkeypatch.setattr(adapter, '_adoption_review', lambda *a: request)
    with pytest.raises(adapter.AdapterError, match='stable_failure'):
        if operation == 'prepare':
            adapter.prepare_adoption(store, candidate, session, plan, proposer='author')
        else:
            adapter.adopt(store, candidate, session, plan, 'a' * 64)
    root = store / candidate
    assert not (root / 'active-2-intent.json').exists()
    assert not list(root.glob('adoption-*-request.json'))


@pytest.mark.parametrize('can_execute', [False, True])
def test_main_gui_consumes_can_execute_with_null_remaining(monkeypatch, can_execute):
    instance = gui.GoalPanel.__new__(gui.GoalPanel)
    plan = {'mode': 'agent', 'sha256': 'a' * 64,
            'goal': {'kind': 'interactive', 'browser': None, 'edits': [{'id': 'e1'}]}}
    events = []
    instance.running = False
    instance.external_busy = lambda: False
    instance.plan = plan
    instance.session = object()
    instance.pause_each_step = SimpleNamespace(get=lambda: False)
    instance.invalidate = lambda: events.append('invalidate')
    instance.open_edit_adapter = lambda: events.append('open')
    instance.start = lambda kind, fn: events.append(kind)
    monkeypatch.setattr(adapter, 'status', lambda *a: {
        'mode': 'stable', 'reviewed': True, 'remaining': None, 'can_execute': can_execute,
        'blocked_reason': None if can_execute else 'failure', 'used': 4})
    instance.execute()
    assert events == (['invalidate', 'execute'] if can_execute else ['open'])
    text = panel.describe_state(adapter.status(None, None))
    assert '正式启用' in text and 'None' not in text


def test_unapproved_release_is_not_displayed_as_enabled():
    text = panel.describe_state({'mode': 'stable', 'reviewed': False, 'can_execute': False,
                                 'used': 0, 'blocked_reason': 'release_not_approved'})
    assert '正式资格待批准' in text
    assert '正式启用' not in text and '已复核离线测试' not in text


@pytest.mark.parametrize('reason', ['failure', 'pending', 'release_not_approved'])
def test_mixed_preflight_refuses_stable_block_without_model_or_child(
        office_setup, monkeypatch, reason):
    root, _ = office_setup
    monkeypatch.setattr(mixed.adapter, 'status', lambda *a: {
        'mode': 'stable', 'remaining': None, 'trial_passed': True,
        'can_execute': False, 'blocked_reason': reason})
    client = OfficeClient()
    with pytest.raises(ComputerError, match=reason):
        mixed.prepare(root, client)
    assert client.calls == 0 and mixed.inspect(root)['state'] == 'ready'
    assert not (root / 'step-0-intent.json').exists()
    assert not list((mixed.ROOT / 'sessions').glob('computer-*'))


def test_mixed_preflight_accepts_stable_null_remaining(office_setup, monkeypatch):
    root, _ = office_setup
    monkeypatch.setattr(mixed.adapter, 'status', lambda *a: {
        'mode': 'stable', 'remaining': None, 'trial_passed': True,
        'can_execute': True, 'blocked_reason': None})
    client = OfficeClient()
    assert mixed.prepare(root, client)['state'] == 'preview'
    assert client.calls == 1
