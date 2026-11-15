"""Offline unified bridge tests. Native UI/Office adapter is stubbed explicitly."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import os
import threading
import time

import pytest

from agent_service import dsh_native_unified as unified, dsh_native_scope as capability
from agent_service import dsh_native_office as native
from agent_service.computer import ComputerError, digest, write_new
from test_dsh_native_office import ctx
from test_dsh_office import ctx as base_ctx
from test_dsh_desktop import Backend, WINDOW, step


@pytest.fixture
def tmp_path(tmp_path_factory):
    return tmp_path_factory.mktemp('un')


@pytest.fixture(autouse=True)
def no_global_discovery(monkeypatch):
    from agent_service import windows_visual_memory
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])


@pytest.fixture
def setup(ctx, tmp_path, monkeypatch):
    parent, records, selected, calls = ctx
    original = unified._Office.__init__
    def fixture_init(self, *args, **kwargs):
        kwargs.update(task_base=parent.task_base, store=parent.store)
        original(self, *args, **kwargs)
    monkeypatch.setattr(unified._Office, '__init__', fixture_init)
    monkeypatch.setattr(capability, '_windows', lambda *a: [deepcopy(WINDOW)])
    monkeypatch.setattr(capability, 'protected_resources', lambda *a: ([], []))
    task = '确认预算、金额改15、状态已确认；选择 Documents 并展开 Documents'
    selected = deepcopy(selected)
    for source in selected:
        for row in source['locations']:
            row.pop('allowed_after')
    office_scope = native.prepare_office(task, records, selected)
    windows_scope = capability.prepare_scope(task, windows=[deepcopy(WINDOW)])
    approved = unified.prepare_unified(task, office_scope, windows_scope)
    prompt = 'Original unified execution instruction'
    binding = unified.frozen_scope(approved, prompt)
    root = tmp_path / 'task'
    root.mkdir()
    backend = Backend()
    job = unified.new_session(root / 'parent/run', root, binding, prompt, backend=backend)
    yield job, approved, backend, calls
    job.close()


def call(job, name, arguments=None, call_id=None):
    return job.tool_handler({'name': name, 'arguments': arguments or {},
                             'request_id': call_id or name, 'call_id': call_id or name})


def edits(packet, file='e1'):
    rows = next(f for f in packet['context']['files'] if f['file'] == file)['content']
    return {'observation_id': packet['observation_id'],
            'changes': [{'target': row['target'], 'after': '预算已确认' if file == 'e1' else 15}
                        for row in rows if row.get('editable')][:1]}


def reviewed(job, arguments, review=None, call_id='edit'):
    results, errors = [], []
    def run():
        try:
            results.append(call(job, 'office_edit', arguments, call_id))
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    until = time.monotonic() + 5
    folder = job.state / 'office-reviews'
    while worker.is_alive() and not [p for p in folder.glob('*.request.json')
            if not p.with_name(p.name.replace('.request.', '.closed.')).exists()] and time.monotonic() < until:
        time.sleep(.01)
    if worker.is_alive():
        assert job.poll_reviews(review or (lambda p: p['sha256'])) == 1
    worker.join(5)
    assert not worker.is_alive() and not errors, errors
    return results[0]


def test_reuses_office_executor_exact_review_and_windows_task(setup):
    job, approved, backend, adapter_calls = setup
    packet = call(job, 'office_observe')
    word = reviewed(job, edits(packet))
    assert word['state'] == 'verified' and len(adapter_calls) == 1, word
    observed = call(job, 'desktop_observe')
    result = call(job, 'desktop_step', step(observed))
    assert result['state'] == 'verified' and backend.actions == ['select']
    seal = job.seal()
    assert seal['proof']['office']['batch_count'] == 1
    assert len(seal['proof']['calls']) == 4
    proof = unified.inspect_unified(job.run_root, expected_scope=approved)
    assert proof['office']['current_records'][0]['path'] != approved['office']['records'][0]['path']
    assert proof['windows']['metrics']['actions'] == 1
    assert proof['office']['completed_targets'][0]['source_id'] == 'e1'


def test_multi_source_batch_refused_before_diff_or_execution(setup):
    job, _, _, adapter_calls = setup
    packet = call(job, 'office_observe')
    arguments = edits(packet)
    arguments['changes'] += edits(packet, 'e2')['changes']
    result = call(job, 'office_edit', arguments)
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert result['code'] == 'native_task_unified_single_source_batch_required'
    assert not adapter_calls and not list((job.state / 'office-reviews').glob('*.request.json'))
    assert not job.seal()['proof']['blocked_unknown']


def test_pause_arriving_in_review_allows_word_then_denies_same_response_next_mutation(setup):
    job, _, backend, adapter_calls = setup
    packet = call(job, 'office_observe')
    def review(plan):
        job.request_pause()
        return plan['sha256']
    assert reviewed(job, edits(packet), review)['state'] == 'verified'
    observed = call(job, 'desktop_observe')
    denied = call(job, 'desktop_step', step(observed))
    assert denied['state'] == 'blocked' and denied['effects'] == 'none'
    assert not backend.actions and len(adapter_calls) == 1
    seal = job.seal()
    assert seal['proof']['calls'][-1]['dispatched'] is False or any(
        c['dispatched'] is False for c in seal['proof']['calls'])
    assert len(job.windows._requests()) == 1


def test_restart_uses_same_journal_and_parent_prefix_not_child_reviews(setup):
    job, approved, backend, adapter_calls = setup
    packet = call(job, 'office_observe')
    reviewed(job, edits(packet))
    observed = call(job, 'desktop_observe')
    call(job, 'desktop_step', step(observed))
    old = job.seal()
    before = unified._inventory(job.run_root)
    task_root, binding, prompt = job.task_root, job.binding, job.prompt
    job.close()
    child = unified.new_session(task_root / 'child/run', task_root, binding, prompt, backend=backend)
    try:
        # SDK call IDs may repeat in a child; internal request IDs may not.
        packet = call(child, 'office_observe')
        assert not edits(packet, 'e1')['changes']
        reviewed(child, edits(packet, 'e2'))
        observed = call(child, 'desktop_observe')
        call(child, 'desktop_step', step(observed, 'expanded', ''), 'expand')
        child.seal()
        parent = unified.inspect_unified(job.run_root)
        latest = unified.inspect_unified(child.run_root)
        assert parent['office']['batch_count'] == 1 and latest['office']['batch_count'] == 2
        assert len(parent['office']['completed_targets']) == 1
        assert parent['windows']['metrics']['actions'] == 1 and latest['windows']['metrics']['actions'] == 2
        assert backend.actions == ['select', 'expand']
        assert [e['id'] for e in adapter_calls[-1]['goal']['edits']] == ['e2']
        assert unified._inventory(job.run_root) == before
        assert len(list((job.state / 'office').glob('review-*.json'))) == 2
        parent_ids = {c['request']['request_id'] for c in old['proof']['calls']}
        assert not parent_ids.intersection(c['request']['request_id'] for c in latest['calls'])
    finally:
        child.close()


def test_unknown_windows_blocks_office_and_seal_and_restart(setup):
    job, _, backend, adapter_calls = setup
    packet = call(job, 'desktop_observe')
    backend.unknown = True
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        call(job, 'desktop_step', step(packet))
    with pytest.raises(ComputerError):
        call(job, 'office_observe')
    with pytest.raises(ComputerError):
        job.seal()
    assert not adapter_calls
    root, binding, prompt = job.task_root, job.binding, job.prompt
    job.close()
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        unified.new_session(root / 'child/run', root, binding, prompt, backend=backend)
    assert backend.actions == ['select']


def test_mapping_preserves_call_id_and_bounds_internal_id(setup):
    job, _, _, _ = setup
    ident = 'a' * 100
    result = call(job, 'office_observe', call_id=ident)
    assert call(job, 'office_observe', call_id=ident) == result
    row = job.office._requests()[0][1]
    assert row['call_id'] == ident and len(row['request_id']) <= 100
    assert row['request_id'].startswith(job.namespace)
    with pytest.raises(ComputerError, match='request_id_reused'):
        call(job, 'desktop_observe', call_id=ident)
    assert len(job.office._requests()) == 1


def test_guard_activation_occurs_on_http_worker_thread(setup):
    job, _, _, _ = setup
    job.office.reopened = True
    seen = []
    old_verify = job.verify
    job.verify = lambda: (seen.append(threading.get_ident()), old_verify())
    errors = []
    worker = threading.Thread(target=lambda: errors.append(call(job, 'office_observe')))
    worker.start(); worker.join(5)
    assert not worker.is_alive() and errors[0]['state'] == 'observed'
    assert seen and all(t == worker.ident for t in seen)
    with pytest.raises(ComputerError, match='guard_required'):
        job.office.handle('office_observe', {}, job.namespace + 'outside')


def test_exclusive_task_lease_prevents_two_live_runs(setup):
    job, _, backend, _ = setup
    with pytest.raises(ComputerError, match='run_owner_active'):
        unified.new_session(job.task_root / 'child/run', job.task_root, job.binding, job.prompt, backend=backend)
    assert not (job.task_root / 'child/run/unified-binding.json').exists()


def test_prefix_byte_tamper_and_orphan_mapping_are_rejected(setup):
    job, _, _, _ = setup
    call(job, 'office_observe')
    job.seal()
    path = job.state / 'office/packets/0001.json'
    original = path.read_bytes()
    old_stat = path.stat()
    path.write_bytes(original + b' ')
    with pytest.raises(ComputerError, match='prefix_changed'):
        unified.inspect_unified(job.run_root)
    path.write_bytes(original)
    os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    write_new(job.run_root / 'unified-calls/orphan.result.json', {})
    with pytest.raises(ComputerError, match='mapping_changed'):
        unified.inspect_unified(job.run_root)


def test_crossprocess_pause_marker_is_bound_to_exact_submission(setup):
    job, _, _, _ = setup
    from agent_service.dsh_native_gateway import encoded
    submission = {'id': 'offline-task', 'run_root': str(job.run_root), 'task': job.prompt}
    write_new(job.run_root.parent / 'submission.json', submission)
    marker = {'schema': 1, 'id': submission['id'], 'run_root': str(job.run_root),
              'submission_sha256': sha256(encoded(submission)).hexdigest()}
    write_new(job.run_root.parent / 'unified-pause-request.json', marker)
    assert job.is_pause_requested()
    assert call(job, 'office_edit', {'irrelevant': 'not dispatched'})['effects'] == 'none'
    (job.run_root.parent / 'unified-pause-request.json').write_text('{"schema":1}')
    with pytest.raises(ComputerError, match='pause_binding_changed'):
        job.is_pause_requested()


def test_explorer_only_and_scope_hash_enforced(setup):
    job, approved, _, _ = setup
    changed = deepcopy(approved)
    changed['office_batch_sources'] = 2
    changed['sha256'] = digest({k: v for k, v in changed.items() if k != 'sha256'})
    with pytest.raises(ComputerError, match='scope_binding_changed'):
        unified.validate_unified(changed, approved['task'])
    changed = deepcopy(approved)
    changed['windows']['windows'][0]['profile'] = 'wps'
    changed['windows']['windows'][0]['class_name'] = 'OpusApp'
    changed['windows']['windows'][0]['image'] = 'C:/WPS/wps.exe'
    changed['windows']['sha256'] = digest({k: v for k, v in changed['windows'].items() if k != 'sha256'})
    changed['sha256'] = digest({k: v for k, v in changed.items() if k != 'sha256'})
    with pytest.raises(ComputerError, match='explorer_scope_required'):
        unified.validate_unified(changed, approved['task'])



def test_review_rejection_is_none_and_other_executor_can_continue(setup):
    job, _, backend, adapter_calls = setup
    packet = call(job, 'office_observe')
    rejected = reviewed(job, edits(packet), lambda plan: None)
    assert rejected['state'] == 'blocked' and rejected['effects'] == 'none'
    packet = call(job, 'desktop_observe')
    assert call(job, 'desktop_step', step(packet))['state'] == 'verified'
    assert not adapter_calls and backend.actions == ['select']
    job.seal()
    assert not unified.inspect_unified(job.run_root)['blocked_unknown']


def test_cumulative_office_batch_budget_is_not_replenished_by_child(setup):
    job, approved, backend, adapter_calls = setup
    root = job.task_root.parent / 'limited'
    root.mkdir()
    scope = deepcopy(approved)
    scope['office']['max_batches'] = 2
    scope['office']['sha256'] = digest({k: v for k, v in scope['office'].items() if k != 'sha256'})
    scope['sha256'] = digest({k: v for k, v in scope.items() if k != 'sha256'})
    binding = unified.frozen_scope(scope, job.prompt)
    parent = unified.new_session(root / 'parent/run', root, binding, job.prompt, backend=backend)
    try:
        packet = call(parent, 'office_observe')
        reviewed(parent, edits(packet))
        parent.seal()
    finally:
        parent.close()
    child = unified.new_session(root / 'child/run', root, binding, job.prompt, backend=backend)
    try:
        packet = call(child, 'office_observe')
        reviewed(child, edits(packet, 'e2'))
        packet = call(child, 'office_observe', call_id='observe-later')
        remaining = edits(packet, 'e2')
        result = call(child, 'office_edit', remaining, 'edit-later')
        assert result['state'] == 'blocked' and result['effects'] == 'none'
        assert result['code'] == 'dsh_office_batch_limit'
        assert len(adapter_calls) == 2 and child.seal()['proof']['office']['batch_count'] == 2
    finally:
        child.close()



def test_missing_windows_journal_is_never_recreated_by_read_or_restart(setup):
    job, _, backend, _ = setup
    job.seal()
    root, binding, prompt = job.task_root, job.binding, job.prompt
    job.close()
    journal = job.state / 'windows'
    journal.rename(job.state / 'archived-windows')
    before = unified._inventory(job.state)
    with pytest.raises(ComputerError, match='receipts_missing'):
        unified._proof(job.state, binding, prompt)
    assert unified._inventory(job.state) == before and not journal.exists()
    with pytest.raises(ComputerError, match='receipts_missing'):
        unified.new_session(root / 'child/run', root, binding, prompt, backend=backend)
    assert unified._inventory(job.state) == before and not journal.exists()



def test_health_attempts_both_executors_before_quarantining_one_failure(setup, monkeypatch):
    job, _, _, _ = setup
    observed = []
    def broken():
        observed.append('office')
        raise ComputerError('dsh_office_source_changed')
    original = job.windows.inspect
    def windows():
        observed.append('windows')
        return original()
    monkeypatch.setattr(job.office, 'inspect', broken)
    monkeypatch.setattr(job.windows, 'inspect', windows)
    with pytest.raises(ComputerError, match='executor_inspection_failed') as caught:
        job.health()
    assert observed == ['office', 'windows']
    assert caught.value.executor_errors == {'office': 'dsh_office_source_changed'}
    assert caught.value.executor_proofs['windows']['blocked'] is None
