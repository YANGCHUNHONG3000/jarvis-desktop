"""Closed-window recovery uses original executors and no identity model calls."""
from copy import deepcopy
import time

import pytest

from agent_service import mixed_tasks as mixed, mixed_window_rebind as rebind, windows_task as task
from agent_service.computer import ComputerError, digest
from test_mixed_tasks import setup, windows_plan, ready, Client, WINDOW
from test_mixed_windows_clarification import GoalClient, ObservedBackend
from test_windows_task import condition, control
from test_mixed_clarification import rewrite, snapshot


NEW = {**WINDOW, 'hwnd': 101, 'pid': 201, 'created': 'new-process', 'title': 'Different display title'}


def native(backend):
    backend.old_exists = False
    backend.rows = [deepcopy(NEW)]
    backend.window_presence = lambda window, *, stop: backend.old_exists if window['hwnd'] == WINDOW['hwnd'] else True
    backend.list_windows = lambda *, stop: deepcopy(backend.rows)
    return backend


def propose(root, backend):
    view = mixed.propose_window_rebind(root, 'w1', deepcopy(NEW), backend=backend)
    assert view['state'] == 'window_rebind_review'
    assert view['window_rebind']['old_window'] == WINDOW
    assert view['window_rebind']['new_window'] == NEW
    return view


def approved(root, backend):
    view = propose(root, backend)
    return mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)


def test_prepared_rebind_preserves_original_and_needs_both_reviews(setup, monkeypatch):
    root, old_view, backend = windows_plan(setup, monkeypatch)
    native(backend)
    old_child = task._inventory(task.safe_root(old_view['current']['task_root']))
    old = snapshot(root)
    proposal = propose(root, backend)
    assert proposal['window_rebind']['mode'] == 'remaining_goal' and backend.calls == []
    with pytest.raises(ComputerError, match='rebind_approval_required'):
        mixed.execute(root, old_view['current']['plan_sha256'])
    view = mixed.approve_window_rebind(root, proposal['window_rebind']['proposal_sha256'], backend=backend)
    assert view['state'] == 'preview' and view['windows'] == [NEW]
    assert view['current']['plan']['conditions'][0]['window'] == NEW
    assert view['current']['plan_sha256'] != old_view['current']['plan_sha256']
    with pytest.raises(ComputerError, match='approval_required'):
        task.run(view['current']['task_root'], backend)
    assert backend.calls == []
    done = mixed.execute(root, view['current']['plan_sha256'])
    assert done['current_index'] == 1 and done['state'] == 'ready' and len(backend.calls) == 1
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert task._inventory(task.safe_root(old_view['current']['task_root'])) == old_child
    assert mixed.inspect(root) == done


def test_unprepared_rebind_uses_new_observation_then_normal_paid_preview(setup, monkeypatch):
    from agent_service import windows_access, windows_auto
    root, _ = ready(setup)
    backend = native(ObservedBackend(control(bounds=[10, 10, 90, 35])))
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    monkeypatch.setattr(windows_access, 'backend_for_binding', lambda _: backend)
    monkeypatch.setattr(windows_auto, 'verify_result', lambda *args: None)
    view = approved(root, backend)
    assert view['state'] == 'ready' and view['window_rebind']['mode'] == 'planning'
    assert backend.calls == [] and not list(root.glob('step-*-plan.json'))
    client = GoalClient()
    view = mixed.prepare(root, client)
    assert len(client.calls) == 1 and view['state'] == 'preview'
    assert view['current']['plan']['conditions'][0]['window'] == NEW
    done = mixed.execute(root, view['current']['plan_sha256'])
    assert done['current_index'] == 1 and len(backend.calls) == 1


def test_observation_window_unavailable_is_proven_before_any_model_retry(setup, monkeypatch):
    from agent_service import windows_access
    root, _ = ready(setup)
    backend = native(ObservedBackend(control(bounds=[10, 10, 90, 35])))
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    backend.observe_error = ComputerError('window_unavailable')
    client = GoalClient()
    with pytest.raises(ComputerError, match='window_unavailable'):
        mixed.prepare(root, client)
    assert client.calls == [] and mixed.inspect(root)['can_rebind']
    assert (root / 'windows-planning/step-0/unavailable.json').exists()
    backend.observe_error = None
    view = approved(root, backend)
    assert view['state'] == 'ready'
    view = mixed.prepare(root, client)
    assert view['state'] == 'preview' and len(client.calls) == 1


def test_completed_prefix_only_readonly_checked_never_in_replacement_child(setup, monkeypatch):
    conditions = [condition(state='expanded', value=1), condition('Downloads')]
    root, view, backend = windows_plan(setup, monkeypatch, conditions=conditions)
    paused = mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    assert paused['state'] == 'paused' and len(backend.calls) == 1
    native(backend)
    original = snapshot(task.safe_root(view['current']['task_root']))
    view = approved(root, backend)
    assert view['window_rebind']['completed_ids'] == ['target_1']
    assert view['window_rebind']['remaining_ids'] == ['target_2']
    assert [c['id'] for c in view['current']['plan']['conditions']] == ['target_2']
    done = mixed.execute(root, view['current']['plan_sha256'])
    assert done['current_index'] == 1 and len(backend.calls) == 2
    assert [call[1] for call in backend.calls] == ['expand', 'select']
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in original.items())


@pytest.mark.parametrize('phase', ['propose', 'approve', 'execute', 'direct'])
def test_old_hwnd_presence_always_blocks_even_if_enumeration_has_only_new(setup, monkeypatch, phase):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    if phase == 'propose':
        backend.old_exists = True
        action = lambda: propose(root, backend)
    elif phase == 'approve':
        view = propose(root, backend)
        backend.old_exists = True
        action = lambda: mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    else:
        view = approved(root, backend)
        if phase == 'direct':
            binding = view['current']
            concrete = {k: v for k, v in binding.items() if k != 'summary'}
            task._save(root / f'step-0-dispatch-{binding["plan_sha256"]}.json', {'binding_sha256': digest(concrete)})
        backend.old_exists = True
        action = (lambda: task.run(view['current']['task_root'], backend)) if phase == 'direct' else (
            lambda: mixed.execute(root, view['current']['plan_sha256']))
    with pytest.raises(ComputerError, match='old_still_exists'):
        action()
    assert backend.calls == []


@pytest.mark.parametrize('change', ['pid', 'created', 'image', 'class_name', 'profile', 'duplicate', 'none'])
def test_new_identity_must_be_uniquely_native_enumerated(setup, monkeypatch, change):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    if change == 'duplicate':
        backend.rows *= 2
    elif change == 'none':
        backend.rows = []
    else:
        backend.rows[0][change] = 999 if change == 'pid' else 'different'
    with pytest.raises(ComputerError):
        propose(root, backend)
    assert backend.calls == [] and not (root / 'window-rebind').exists()


@pytest.mark.parametrize('phase', ['approve', 'execute', 'direct'])
def test_completed_state_drift_is_never_repaired(setup, monkeypatch, phase):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    if phase == 'approve':
        view = propose(root, backend)
        action = lambda: mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    else:
        view = approved(root, backend)
        if phase == 'direct':
            concrete = {k: v for k, v in view['current'].items() if k != 'summary'}
            task._save(root / f'step-0-dispatch-{view["current"]["plan_sha256"]}.json', {'binding_sha256': digest(concrete)})
            action = lambda: task.run(view['current']['task_root'], backend)
        else:
            action = lambda: mixed.execute(root, view['current']['plan_sha256'])
    backend.controls[0]['expanded'] = 0
    with pytest.raises(ComputerError, match='completed_not_satisfied'):
        action()
    assert len(backend.calls) == 1


@pytest.mark.parametrize('target', ['manifest', 'parent_plan', 'source_child', 'source_record', 'proposal', 'approval'])
def test_ancestor_or_approval_drift_is_failclosed(setup, monkeypatch, target):
    root, old_view, backend = windows_plan(setup, monkeypatch)
    native(backend)
    view = approved(root, backend)
    paths = {'manifest': root / 'manifest.json', 'parent_plan': root / 'step-0-plan.json',
             'source_child': task.safe_root(old_view['current']['task_root']) / 'task.json',
             'source_record': root / 'windows-planning/step-0/request.json',
             'proposal': root / 'window-rebind/step-0-1/proposal.json',
             'approval': root / 'window-rebind/step-0-1/approval.json'}
    value = mixed._load(paths[target])
    value['tampered'] = True
    rewrite(paths[target], value)
    with pytest.raises(ComputerError):
        mixed.execute(root, view['current']['plan_sha256'])
    assert backend.calls == []


def test_unknown_child_or_missing_model_response_cannot_rebind(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    native(backend)
    backend.result = {'ok': False, 'state': 'unknown', 'effects': 'unknown'}
    mixed.execute(root, view['current']['plan_sha256'])
    assert not mixed.inspect(root)['can_rebind']
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        propose(root, backend)
    assert len(backend.calls) == 1


def test_expired_proposal_does_not_get_approved(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    view = propose(root, backend)
    monkeypatch.setattr(time, 'time', lambda: view['window_rebind']['created'] + 1801)
    with pytest.raises(ComputerError, match='expired'):
        mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    assert not (root / 'window-rebind/step-0-1/approval.json').exists()


def test_closed_and_reopened_again_gets_another_immutable_child_version(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    first = approved(root, backend)
    third = {**NEW, 'hwnd': 102, 'pid': 202, 'created': 'third-process'}
    backend.rows = [third]
    backend.window_presence = lambda window, *, stop: False
    view = mixed.propose_window_rebind(root, 'w1', third, backend=backend)
    assert view['window_rebind']['old_window'] == NEW
    view = mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    assert view['current']['task_root'] != first['current']['task_root']
    assert view['current']['plan']['conditions'][0]['window'] == third
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1


def test_nonretain_completed_is_omitted_and_may_change_after_remaining_action(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(retain=False), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = approved(root, backend)
    assert view['window_rebind']['completed_conditions'] == []
    original_act = backend.act
    def select_other(*args, **kwargs):
        result = original_act(*args, **kwargs)
        backend.controls[0]['selected'] = False
        return result
    backend.act = select_other
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1
    assert len(backend.calls) == 2 and backend.controls[0]['selected'] is False


def test_explicit_failed_child_with_no_effects_can_rebind(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    backend.result = {'ok': False, 'state': 'failed', 'effects': 'none'}
    failed = mixed.execute(root, view['current']['plan_sha256'])
    assert failed['state'] == 'failed' and failed['can_rebind']
    backend.result = None
    native(backend)
    view = approved(root, backend)
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1


def test_observation_drift_before_approval_requires_another_review(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    view = propose(root, backend)
    backend.controls[0]['name'] = 'Unreviewed different document'
    with pytest.raises(ComputerError, match='observation_changed|target_unavailable'):
        mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    assert backend.calls == []


def test_all_four_local_proposals_are_bounded_and_old_files_unchanged(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    first = snapshot(root)
    for _ in range(4):
        view = propose(root, backend)
    assert not view['can_rebind']
    with pytest.raises(ComputerError, match='limit'):
        propose(root, backend)
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in first.items())


@pytest.mark.parametrize('target', ['omit_manifest', 'omit_source_plan', 'downgrade_source'])
def test_proposal_cannot_omit_critical_ancestor_evidence(setup, monkeypatch, target):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    propose(root, backend)
    path = root / 'window-rebind/step-0-1/proposal.json'
    value = mixed._load(path)
    if target == 'downgrade_source':
        value['source'] = {'binding': None, 'child_sha256': None, 'completed_ids': []}
        value['remaining_goal'] = None
    else:
        del value['parent_inventory']['manifest.json' if target == 'omit_manifest' else 'step-0-plan.json']
    rewrite(path, value)
    with pytest.raises(ComputerError):
        mixed.inspect(root)


def test_ancestor_child_lease_is_held_during_replacement_action(setup, monkeypatch):
    root, old_view, backend = windows_plan(setup, monkeypatch)
    native(backend)
    view = approved(root, backend)
    original_act = backend.act
    def attempt_competing_run(*args, **kwargs):
        with pytest.raises(ComputerError, match='active'):
            task.run(old_view['current']['task_root'], backend)
        return original_act(*args, **kwargs)
    backend.act = attempt_competing_run
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1


@pytest.mark.parametrize('change_stage', ['propose', 'approve', 'execute'])
def test_multigeneration_retained_ancestor_is_still_readonly_required(setup, monkeypatch, change_stage):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    first = approved(root, backend)
    third = {**NEW, 'hwnd': 102, 'pid': 202, 'created': 'third-process'}
    backend.rows = [third]
    backend.window_presence = lambda window, *, stop: False
    if change_stage == 'propose':
        backend.controls[0]['expanded'] = 0
        action = lambda: mixed.propose_window_rebind(root, 'w1', third, backend=backend)
    else:
        view = mixed.propose_window_rebind(root, 'w1', third, backend=backend)
        assert view['window_rebind']['completed_ids'] == first['window_rebind']['completed_ids']
        assert view['window_rebind']['completed_conditions'][0]['window'] == third
        if change_stage == 'approve':
            action = lambda: mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
        else:
            view = mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
            action = lambda: mixed.execute(root, view['current']['plan_sha256'])
        backend.controls[0]['expanded'] = 0
    with pytest.raises(ComputerError, match='completed_not_satisfied'):
        action()
    assert len(backend.calls) == 1


def test_missing_model_response_remains_unknown_and_cannot_rebind(setup, monkeypatch):
    from agent_service import windows_access
    root, _ = ready(setup)
    backend = native(ObservedBackend(control(bounds=[10, 10, 90, 35])))
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    client = GoalClient(error=RuntimeError('network response lost'))
    with pytest.raises(RuntimeError):
        mixed.prepare(root, client)
    assert not mixed.inspect(root)['can_rebind']
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        propose(root, backend)
    assert len(client.calls) == 1 and backend.calls == []


def test_approved_remaining_goal_crash_cannot_fall_back_to_whole_instruction_planning(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    proposal = propose(root, backend)
    create = rebind._create_remaining
    def crash(*args):
        raise RuntimeError('crash after approval before child publication')
    monkeypatch.setattr(rebind, '_create_remaining', crash)
    with pytest.raises(RuntimeError):
        mixed.approve_window_rebind(root, proposal['window_rebind']['proposal_sha256'], backend=backend)
    assert mixed.inspect(root)['state'] == 'ready' and not mixed.inspect(root)['can_rebind']
    monkeypatch.setattr(rebind, '_create_remaining', create)
    client = Client(error=True)
    view = mixed.prepare(root, client)
    assert client.calls == 0 and view['state'] == 'preview'
    assert [c['id'] for c in view['current']['plan']['conditions']] == ['target_2']
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1
    assert [call[1] for call in backend.calls] == ['expand', 'select']


def test_pending_rebind_never_resumes_the_old_paused_child(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    propose(root, backend)
    old = task._inventory(task.safe_root(view['current']['task_root']))
    with pytest.raises(ComputerError, match='rebind_approval_required'):
        mixed.execute(root, view['current']['plan_sha256'])
    assert task._inventory(task.safe_root(view['current']['task_root'])) == old
    assert len(backend.calls) == 1


def limited_plan(setup, monkeypatch, maximum, conditions):
    from agent_service import windows_intent
    parser = windows_intent._goal
    def limited(*args, **kwargs):
        return {**parser(*args, **kwargs), 'max_steps': maximum}
    monkeypatch.setattr(windows_intent, '_goal', limited)
    return windows_plan(setup, monkeypatch, conditions=conditions)


def legacy_approved(root, backend):
    """Construct a historical v1 preview without executing or rewriting history."""
    view = propose(root, backend)
    path = task.safe_root(view['window_rebind']['record'])
    value = mixed._load(path / 'proposal.json')
    value['schema'] = 1
    del value['source']['actions']
    del value['remaining_observations']
    value['remaining_goal']['max_steps'] = value['source']['binding']['plan']['max_steps']
    rewrite(path / 'proposal.json', value)
    task._save(path / 'approval.json', {'proposal_sha256': digest(value),
        'observation': backend.observe(value['new_window'], stop=lambda: False),
        'completed_observations': rebind._readonly(value['completed_conditions'], backend, stop=lambda: False)})
    view = mixed.inspect(root)
    _, config = mixed._config(root)
    # Model only the old implementation's publication step. The new guard is
    # restored for every assertion below and rejects legacy dispatch.
    rebind._create_remaining(root, config, view, {**view['window_rebind'], 'schema': 2})
    return mixed.inspect(root)


def historical_legacy_execute(root, view, backend, monkeypatch):
    fresh = rebind._fresh
    def old_fresh(info, *args, **kwargs):
        return fresh({**info, 'schema': 2}, *args, **kwargs)
    with monkeypatch.context() as context:
        context.setattr(rebind, '_fresh', old_fresh)
        return mixed.execute(root, view['current']['plan_sha256'])


def test_schema2_deducts_original_actions_and_persists_their_count(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 3,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = approved(root, backend)
    assert view['window_rebind']['schema'] == 2
    assert view['window_rebind']['source']['actions'] == 1
    assert view['current']['plan']['max_steps'] == 2


def test_exhausted_original_allowance_cannot_be_reset_by_rebinding(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 1,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    assert not mixed.inspect(root)['can_rebind']
    with pytest.raises(ComputerError, match='action_limit'):
        propose(root, backend)
    assert not (root / 'window-rebind').exists() and len(backend.calls) == 1


def test_multigeneration_budget_uses_unique_ancestor_children(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 5,
        [condition(state='expanded', value=1), condition('Downloads', state='expanded', value=1), condition()])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = approved(root, backend)
    assert view['current']['plan']['max_steps'] == 4
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    third = {**NEW, 'hwnd': 102, 'pid': 202, 'created': 'third-process'}
    backend.rows = [third]
    backend.window_presence = lambda window, *, stop: False
    view = mixed.propose_window_rebind(root, 'w1', third, backend=backend)
    assert view['window_rebind']['source']['actions'] == 1
    assert view['window_rebind']['remaining_goal']['max_steps'] == 3
    view = mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1
    assert len(backend.calls) == 3


def test_legacy_failed_zero_action_child_is_readonly_source_for_schema2(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 3,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = legacy_approved(root, backend)
    candidates = backend.candidates
    backend.candidates = lambda observed, target: ([] if observed['window']['hwnd'] == NEW['hwnd']
                                                   else candidates(observed, target))
    failed = historical_legacy_execute(root, view, backend, monkeypatch)
    assert failed['state'] == 'failed' and len(backend.calls) == 1
    assert task._scan(task.safe_root(view['current']['task_root']))['actions'] == 0
    historical = snapshot(root)
    old_child = task._inventory(task.safe_root(view['current']['task_root']))
    with pytest.raises(ComputerError, match='legacy_readonly'):
        task.run(view['current']['task_root'], backend)
    backend.candidates = candidates
    third = {**NEW, 'hwnd': 102, 'pid': 202, 'created': 'third-process'}
    backend.rows = [third]
    backend.window_presence = lambda window, *, stop: False
    view = mixed.propose_window_rebind(root, 'w1', third, backend=backend)
    assert view['window_rebind']['schema'] == 2 and view['window_rebind']['source']['actions'] == 0
    assert view['window_rebind']['remaining_goal']['max_steps'] == 2
    view = mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    assert mixed.execute(root, view['current']['plan_sha256'])['current_index'] == 1
    assert task._inventory(task.safe_root(failed['current']['task_root'])) == old_child
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in historical.items())


def test_legacy_failed_none_effect_action_still_spends_original_budget(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 2,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = legacy_approved(root, backend)
    backend.result = {'ok': False, 'state': 'failed', 'effects': 'none'}
    failed = historical_legacy_execute(root, view, backend, monkeypatch)
    assert failed['state'] == 'failed' and not failed['can_rebind']
    assert len(backend.calls) == 2
    with pytest.raises(ComputerError, match='action_limit'):
        propose(root, backend)


def test_verified_legacy_history_remains_readable_under_original_total_limit(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 2,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    view = legacy_approved(root, backend)
    done = historical_legacy_execute(root, view, backend, monkeypatch)
    old = snapshot(root)
    assert done['current_index'] == 1 and mixed.inspect(root) == done
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())


@pytest.mark.parametrize('phase', ['propose', 'approve'])
@pytest.mark.parametrize('kind', ['missing', 'ambiguous'])
def test_new_window_missing_or_ambiguous_remaining_target_is_rejected_before_dispatch(setup, monkeypatch, phase, kind):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    if phase == 'approve':
        view = propose(root, backend)
    backend.controls = [] if kind == 'missing' else [*backend.controls,
        {**deepcopy(backend.controls[0]), 'id': 'duplicate-semantic-target', 'runtime_id': [20, 30]}]
    action = (lambda: propose(root, backend)) if phase == 'propose' else (
        lambda: mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend))
    with pytest.raises(ComputerError, match='target_unavailable'):
        action()
    assert backend.calls == []


def test_repeated_pending_proposals_do_not_double_charge_the_same_source_actions(setup, monkeypatch):
    root, view, backend = limited_plan(setup, monkeypatch, 3,
        [condition(state='expanded', value=1), condition('Downloads')])
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    native(backend)
    for _ in range(4):
        view = propose(root, backend)
        assert view['window_rebind']['source']['actions'] == 1
        assert view['window_rebind']['remaining_goal']['max_steps'] == 2


def test_observed_enabled_offscreen_target_is_preserved_for_existing_reveal_route(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    backend.controls[0]['visible'] = False
    view = approved(root, backend)
    assert view['state'] == 'preview' and backend.calls == []
    assert view['window_rebind']['remaining_observations'][0]['controls'][0]['visible'] is False


@pytest.mark.parametrize('target', ['actions', 'max_steps', 'target_proof'])
def test_schema2_budget_and_target_proofs_cannot_be_forged(setup, monkeypatch, target):
    root, _, backend = windows_plan(setup, monkeypatch)
    native(backend)
    propose(root, backend)
    path = root / 'window-rebind/step-0-1/proposal.json'
    value = mixed._load(path)
    if target == 'actions':
        value['source']['actions'] += 1
    elif target == 'max_steps':
        value['remaining_goal']['max_steps'] -= 1
    else:
        value['remaining_observations'][0]['controls'] = []
    rewrite(path, value)
    with pytest.raises(ComputerError):
        mixed.inspect(root)
