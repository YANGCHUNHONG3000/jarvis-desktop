"""Real DSH loop + original sessions over offline native and temporary ledger doubles."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from agent_service import dsh_gui_run as gui, dsh_gui_resume as continuation, dsh_office, dsh_model
from agent_service import office_scope, openai_profile, windows_visual_memory
from agent_service.computer import ComputerError, digest, read_record
from agent_service.openmaus_gateway import _encode
from test_dsh_office import ctx as office_context
from test_dsh_desktop import Backend, WINDOW


@pytest.fixture
def paused(office_context, tmp_path, monkeypatch):
    old, records, _, edits = office_context
    backend = Backend()
    backend.list_windows = lambda **kwargs: [deepcopy(WINDOW)]
    monkeypatch.setattr(gui, 'AutoWindowsBackend', lambda **kwargs: backend)
    monkeypatch.setattr(gui, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])
    monkeypatch.setattr(gui, 'model_identity', lambda: {'model': openai_profile.MODEL})
    original_office = dsh_office.OfficeSession
    def office(*args, **kwargs):
        return original_office(*args, store=old.store, task_base=old.task_base, **kwargs)
    monkeypatch.setattr(dsh_office, 'OfficeSession', office)
    operations = ['desktop_observe', 'desktop_step', 'office_observe', 'office_edit']
    class Client:
        count = 0
        def complete(self, system, user, **kwargs):
            self.count += 1
            operation = operations.pop(0)
            messages = json.loads(user)['messages']
            replies = [m['content'][0]['value'] if m['content'][0]['type'] == 'json'
                       else json.loads(m['content'][0]['text']) for m in messages if m.get('role') == 'tool']
            packet = replies[-1] if replies else None
            args = {}
            if operation == 'desktop_step':
                row = next(c for w in packet['context']['windows'] for c in w['candidates'] if c['label'] == 'Documents')
                args = {'observation_id': packet['observation_id'], 'stage_instruction': '选择Documents',
                        'remaining_instruction': '把Excel预算B2改为15',
                        'conditions': [{'id': row['id'], 'state': 'selected', 'value': True, 'retain': True}]}
            elif operation == 'office_edit':
                row = next(r for f in packet['context']['files'] for r in f['content'] if r['at'] == {'sheet': '预算', 'cell': 'B2'})
                args = {'observation_id': packet['observation_id'], 'changes': [{'target': row['target'], 'after': 15}]}
            turn = ({'type': 'text', 'text': '完成已核验的剩余修改'} if operation == 'text' else
                    {'type': 'tool_call', 'id': f'tool-{self.count}', 'name': operation, 'arguments': args})
            self.last_call = {'state': 'settled', 'provider': 'openai', 'model': openai_profile.MODEL,
                'returned_model': openai_profile.MODEL, 'reservation_id': f'offline-{self.count}', 'charged_micro': 12,
                'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}}
            return turn
    client = Client()
    monkeypatch.setattr(gui, 'DSHModel', lambda root, **kwargs: dsh_model.DSHModel(root, client, **kwargs))
    prepared = gui.prepare('先选择Documents，再把Excel预算B2改为15', records,
                           base=tmp_path.parent / 'r', include_windows=True)
    root, catalog = Path(prepared['root']), prepared['catalog']
    index = next(i for i, row in enumerate(catalog['files'][1]['entries']) if row['at'] == {'sheet': '预算', 'cell': 'B2'})
    chosen = office_scope.selection_from_indices(catalog, [(1, index)])
    result = gui.run(root, chosen, lambda _: None, window_index=0, seconds=120)
    assert result['status'] == 'stopped' and client.count == 4 and backend.actions == ['select'] and edits == []
    ledger = tmp_path / 'ledger.sqlite'
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE reservations(id TEXT PRIMARY KEY, charge_micro INTEGER, settled_at REAL, usage_json TEXT)')
    monkeypatch.setattr(continuation, 'DEFAULT_LEDGER', ledger)
    def receipts(segment):
        # Simulate authenticated production receipts against an isolated SQLite ledger.
        # These temporary doubles do not establish real cloud/native qualification.
        started = read_record(segment / 'model/started.json'); started['proof_kind'] = 'production'
        (segment / 'model/started.json').write_bytes(_encode(started))
        for folder in sorted((segment / 'model').glob('call-*')):
            intent, reply, proof = [read_record(folder / name) for name in ('intent.json', 'response.json', 'result.json')]
            call = proof['last_call']; usage = call['usage']
            with sqlite3.connect(ledger) as db:
                db.row_factory = sqlite3.Row
                db.execute('INSERT OR REPLACE INTO reservations VALUES(?,?,?,?)',
                    (call['reservation_id'], call['charged_micro'], 1.0, json.dumps(usage)))
                row = dict(db.execute('SELECT * FROM reservations WHERE id=?', (call['reservation_id'],)).fetchone())
            intent['proof_kind'] = reply['receipt']['proof_kind'] = proof['proof_kind'] = 'production'
            (folder / 'intent.json').write_bytes(_encode(intent))
            (folder / 'response.json').write_bytes(_encode(reply))
            proof.update(ledger_row=row, response_sha256=sha256((folder / 'response.json').read_bytes()).hexdigest())
            (folder / 'result.json').write_bytes(_encode(proof))
    receipts(root)
    return {'root': root, 'backend': backend, 'client': client, 'operations': operations,
            'edits': edits, 'receipts': receipts, 'ledger': ledger}


def test_actual_loop_resumes_same_sessions_without_replaying_verified_windows(paused):
    root = paused['root']; before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    view = gui.preview_resume(root)
    assert view['remaining_limits'] == {'model_calls': 4, 'seconds': view['remaining_limits']['seconds'],
                                        'office_batches': 4, 'desktop_actions': 5}
    assert view['remaining_limits']['seconds'] < 120
    assert len(view['completed_summary']['desktop_stages']) == 1
    paused['operations'][:] = ['office_observe', 'office_edit', 'text']
    result = gui.resume(root, lambda plan: plan['sha256'], approval=view['token'])
    assert result['status'] == 'finished', result
    assert paused['client'].count == 7 and paused['backend'].actions == ['select'] and len(paused['edits']) == 1
    assert all(p.read_bytes() == content for p, content in before.items())
    attempt = root / 'continuations/0001'; paused['receipts'](attempt)
    checked = gui.inspect(root)
    assert checked['cumulative_usage']['settled_calls'] == 7 and checked['office']['batch_count'] == 1
    assert checked['office']['completed_targets'][0]['after'] == 15
    ids = [continuation._read(p)['request_id'] for p in (root / 'office/requests').glob('*.intent.json')]
    assert any(i.startswith('c0001-') for i in ids)
    assert continuation._read(root / 'office/session.json')['schema'] == 2


@pytest.mark.parametrize('damage', ['approval', 'missing_result', 'unknown_model', 'response', 'ledger', 'test_double', 'finished', 'projection'])
def test_resume_rejects_unproven_boundary_or_paid_call_without_any_new_call(paused, damage):
    root = paused['root']; view = gui.preview_resume(root); calls = paused['client'].count
    if damage == 'approval':
        with pytest.raises(ComputerError, match='approval_required'): gui.resume(root, lambda _: None, approval='0' * 64)
        assert not (root / 'continuations').exists()
        return
    if damage == 'missing_result': (root / 'office/requests/0002.result.json').unlink()
    elif damage == 'unknown_model': (root / 'model/call-04/unknown.json').write_text('{}')
    elif damage == 'response': (root / 'model/call-04/response.json').write_text('{}')
    elif damage == 'ledger':
        with sqlite3.connect(paused['ledger']) as db: db.execute('UPDATE reservations SET charge_micro=999')
    elif damage == 'test_double':
        path = root / 'model/started.json'; row = read_record(path); row['proof_kind'] = 'test_double'; path.write_bytes(_encode(row))
    elif damage == 'projection': (root / 'model/call-04/projection.json').write_text('{}')
    else:
        path = root / 'result.json'; row = read_record(path); row['status'] = 'finished'; path.write_bytes(_encode(row))
    with pytest.raises((ValueError, OSError, KeyError)): gui.preview_resume(root)
    assert paused['client'].count == calls and paused['backend'].actions == ['select']


def test_parent_lease_prevents_concurrent_preview_and_cancel_does_not_create_attempt(paused):
    root = paused['root']
    with continuation.own_parent(root):
        with pytest.raises(ComputerError, match='run_owner_active'): gui.preview_resume(root)
    view = gui.preview_resume(root)
    with pytest.raises(ComputerError, match='stopped'):
        gui.resume(root, lambda _: None, approval=view['token'], stop=lambda: True)
    assert not (root / 'continuations').exists() and paused['client'].count == 4


def test_guard_is_not_a_generic_callable_or_reopened_flag_switch(paused):
    from agent_service.dsh_office import OfficeSession
    with pytest.raises(ComputerError, match='guard_invalid'):
        OfficeSession(paused['root'] / 'office', 'instruction', [], [], continuation_guard=lambda *args: True)


def test_missing_continuation_result_blocks_readonly_and_shared_claim_guard(paused, monkeypatch):
    root = paused['root']; view = gui.preview_resume(root)
    def crash(*args, **kwargs): raise KeyboardInterrupt('simulated process loss before model')
    monkeypatch.setattr(gui, '_run_segment', crash)
    with pytest.raises(KeyboardInterrupt): gui.resume(root, lambda _: None, approval=view['token'])
    with pytest.raises(ComputerError, match='pending_unknown'): gui.inspect(root)
    with pytest.raises(ComputerError, match='prior_run_unresolved'): gui.protected_resources(gui.CLAIMS)
    assert paused['client'].count == 4


def test_second_rejected_segment_keeps_cumulative_limits_and_single_parent(paused):
    root = paused['root']; first = gui.preview_resume(root)
    paused['operations'][:] = ['office_observe', 'office_edit']
    result = gui.resume(root, lambda _: None, approval=first['token'])
    assert result['status'] == 'stopped' and not result.get('inspect_error')
    paused['receipts'](root / 'continuations/0001')
    second = gui.preview_resume(root)
    assert second['parent_segment'] == '0001' and second['remaining_limits']['model_calls'] == 2
    assert second['remaining_limits']['seconds'] < first['remaining_limits']['seconds']
    with pytest.raises(ComputerError, match='approval_required'):
        gui.resume(root, lambda _: None, approval=first['token'])
    assert paused['client'].count == 6 and paused['backend'].actions == ['select'] and not paused['edits']


def test_guard_rechecks_snapshot_after_diff_approval_before_office_dispatch(paused):
    root = paused['root']; view = gui.preview_resume(root)
    paused['operations'][:] = ['office_observe', 'office_edit']
    def approve(plan):
        path = root / 'input.json'; row = read_record(path); row['instruction'] += ' tampered'
        path.write_bytes(_encode(row))
        return plan['sha256']
    result = gui.resume(root, approve, approval=view['token'])
    assert result['status'] == 'stopped' and result.get('inspect_error')
    reply = continuation._read(root / 'office/requests/0004.result.json')['result']
    assert reply['state'] == 'blocked' and reply['effects'] == 'none'
    assert not paused['edits'] and not list((root / 'office').glob('batch-*.json'))
    with pytest.raises(ComputerError): gui.preview_resume(root)


def test_cumulative_time_and_call_budget_uses_evidence_not_summary(paused):
    root = paused['root']; path = root / 'result.json'; row = read_record(path)
    row['model_usage']['settled_calls'] = 0; path.write_bytes(_encode(row))
    assert gui.preview_resume(root)['remaining_limits']['model_calls'] == 4
    row['elapsed_seconds'] = 120; path.write_bytes(_encode(row))
    with pytest.raises(ComputerError, match='limit_reached'): gui.preview_resume(root)
    assert paused['client'].count == 4


def test_continuation_requires_new_observation_before_old_desktop_step(paused, monkeypatch):
    root = paused['root']; view = gui.preview_resume(root); seen = []
    old = continuation._read(root / 'desktop/requests/0002.intent.json')['arguments']
    class Process:
        def __init__(self, spec): pass
        def run(self, init, model, handler, **kwargs):
            seen.append(handler({'request_id': 'dsh-1', 'name': 'desktop_step', 'arguments': old}))
            return {'status': 'completed', 'model_calls': 0, 'tool_calls': 1}
    monkeypatch.setattr(gui, 'DSHProcess', Process)
    gui.resume(root, lambda _: None, approval=view['token'])
    assert seen[0]['code'] == 'dsh_gui_fresh_observation_required' and seen[0]['effects'] == 'none'
    assert paused['backend'].actions == ['select'] and paused['client'].count == 4


def test_explicit_live_guard_allows_reopened_direct_dispatch_and_expires(tmp_path, monkeypatch):
    from agent_service.dsh_continuation import ContinuationGuard
    from agent_service.dsh_direct import DirectDesktopSession
    from test_dsh_desktop import INSTRUCTION, scope, step
    from agent_service.computer import write_new
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])
    root = tmp_path.parent / 'live-direct'; root.mkdir()
    write_new(root / 'continuation.lease', {'schema': 1})
    backend = Backend()
    original = DirectDesktopSession(root / 'desktop', INSTRUCTION, [WINDOW], backend, scope=scope())
    stopped = __import__('threading').Event()
    configurations = {str(original.root): digest(original._configuration())}
    with continuation.own_parent(root) as stream:
        def verify(): assert not stream.closed
        guard = ContinuationGuard('c0001-', configurations, verify, stopped)
        reopened = DirectDesktopSession(original.root, INSTRUCTION, [WINDOW], backend,
                                        scope=scope(), continuation_guard=guard)
        assert reopened.reopened is True
        with guard.activate():
            packet = reopened.desktop_observe({}, 'c0001-o')
            assert reopened.desktop_step(step(packet), 'c0001-s')['state'] == 'verified'
        with pytest.raises(ComputerError, match='guard_required'): reopened.desktop_observe({}, 'c0001-late')
    assert backend.actions == ['select'] and reopened.reopened is True
