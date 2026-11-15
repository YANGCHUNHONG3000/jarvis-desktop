"""Office parent boundaries with real OOXML snapshots/copy preservation.

The qualified adapter/native boundary is explicitly stubbed; these are not live
Office qualification or native success evidence.
"""
from copy import deepcopy
import json
from pathlib import Path
import uuid

import pytest
from openpyxl import load_workbook

from agent_service import dsh_office as office, office_edit as edit
from agent_service.computer import ComputerError, digest, read_record, write_new
from agent_service.computer_agent_tools import _save as save_agent
from test_office_edit import word_fixture, sheet_fixture


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    word, sheet = tmp_path / 'original.docx', tmp_path / 'original.xlsx'
    word_fixture(word)
    sheet_fixture(sheet)
    records = [{'path': str(p), 'sha256': edit._hash(p)} for p in (word, sheet)]
    scope = [
        {'source_id': 'e1', 'locations': [{'at': {'paragraph_index': 1}, 'allowed_after': ['预算已确认']}]},
        {'source_id': 'e2', 'locations': [
            {'at': {'sheet': '预算', 'cell': 'B2'}, 'allowed_after': [15]},
            {'at': {'sheet': '预算', 'cell': 'C2'}, 'allowed_after': ['已确认']}]}]
    calls = []
    monkeypatch.setattr(office.adapter, 'status', lambda *a: {'mode': 'stable', 'can_execute': True})

    def select_outputs(rows, **kwargs):
        refs = []
        for row in rows:
            assert edit._hash(row['path']) == row['sha256']
            refs.append({'kind': 'offline_test', 'artifact': row['path'], 'sha256': row['sha256']})
        return refs

    def verify_references(files, refs, **kwargs):
        assert refs == select_outputs([{'path': str(p), 'sha256': ref['sha256']} for p, ref in zip(files, refs)])

    monkeypatch.setattr(office.handoff, 'select_outputs', select_outputs)
    monkeypatch.setattr(office.handoff, 'verify_references', verify_references)

    def execute(store, candidate, session, plan, *, approval, **kwargs):
        assert approval == plan['sha256']
        office.adapter._plan(session, plan)
        calls.append(deepcopy(plan))
        artifacts = []
        for item in plan['goal']['edits']:
            folder = tmp_path / 'tasks' / ('task-' + uuid.uuid4().hex) / 'edit'
            folder.mkdir(parents=True)
            suffix = '.docx' if item['spec']['kind'] == 'document' else '.xlsx'
            output = folder / ('edited' + suffix)
            source = Path(item['source_root']) / ('source' + suffix)
            edit._make_copy(item['spec'], source, output)
            edit.verify_preservation(source, output, item['spec'])
            save_agent(folder / 'edit-manifest.json', {'source_root': item['source_root'], 'spec': item['spec']})
            artifacts.append({'kind': item['spec']['kind'], 'path': str(output), 'sha256': edit._hash(output)})
        run = session.root / 'goals' / (plan['sha256'] + '.run')
        run.mkdir()
        outcome = {'ok': True, 'artifacts': artifacts, 'test_boundary': 'offline_only'}
        write_new(run / 'outcome.json', outcome)
        proof = {'run': str(run), 'artifacts': artifacts, 'evidence_sha256': digest(outcome)}
        write_new(run / 'p.json', proof)
        return {'outcome': outcome, 'proof': proof}

    def verified(session, plan, outcome):
        run = session.root / 'goals' / (plan['sha256'] + '.run')
        assert read_record(run / 'outcome.json') == outcome
        proof = read_record(run / 'p.json')
        assert proof['evidence_sha256'] == digest(outcome)
        for artifact in proof['artifacts']:
            assert edit._hash(artifact['path']) == artifact['sha256']
        return proof

    monkeypatch.setattr(office.adapter, 'execute', execute)
    monkeypatch.setattr(office.adapter, '_verified', verified)
    session = office.OfficeSession(tmp_path / 'parent', '确认预算、金额改15、状态已确认', records, scope,
                                  task_base=tmp_path / 'tasks', store=tmp_path / 'store')
    return session, records, scope, calls


def observe(session, request='observe'):
    result = session.handle('office_observe', {}, request)
    assert result['state'] == 'observed', result
    return result


def changes(packet, *positions):
    wanted = set(positions)
    return [{'target': row['target'], 'after': row['allowed_after'][0]}
            for file in packet['context']['files'] for row in file['content']
            if (file['file'], digest(row['at'])) in wanted and row['editable']]


def arguments(packet, *positions):
    return {'observation_id': packet['observation_id'], 'changes': changes(packet, *positions)}


WORD = ('e1', digest({'paragraph_index': 1}))
B2 = ('e2', digest({'sheet': '预算', 'cell': 'B2'}))
C2 = ('e2', digest({'sheet': '预算', 'cell': 'C2'}))


def test_observation_is_scoped_model_free_and_path_free(ctx, monkeypatch):
    session, records, _, calls = ctx
    monkeypatch.setattr(office.intent, 'propose', lambda *a, **kw: pytest.fail('second planner'))
    packet = observe(session)
    saved = office.records_io._load(session.root / 'packets' / '0001.json')[0]
    assert saved['context']['instruction'] == session.instruction
    assert packet['context'] == {'files': saved['context']['files']}
    assert packet['observation_id'] == saved['observation_id'] == digest(
        {k: v for k, v in saved.items() if k != 'observation_id'})
    wire = json.dumps(packet['context'], ensure_ascii=False)
    assert str(session.root) not in wire and records[0]['path'] not in wire
    assert [len(f['content']) for f in packet['context']['files']] == [1, 2]
    assert all(row['editable'] for f in packet['context']['files'] for row in f['content'])
    assert calls == [] and packet['metrics']['model_calls'] == 0


def test_two_formats_then_subset_uses_verified_copy_and_preserves_originals(ctx):
    session, records, _, calls = ctx
    before = [Path(r['path']).read_bytes() for r in records]
    packet = observe(session)
    result = session.handle('office_edit', arguments(packet, WORD, B2), 'edit1')
    assert result['state'] == 'verified', result
    assert [e['id'] for e in calls[0]['goal']['edits']] == ['e1', 'e2']
    packet2 = observe(session, 'observe2')
    assert all('target' not in row for f in packet2['context']['files'] for row in f['content'] if row.get('completed'))
    assert len(changes(packet2, C2)) == 1
    second = session.handle('office_edit', arguments(packet2, C2), 'edit2')
    assert second['state'] == 'verified', second
    assert [e['id'] for e in calls[1]['goal']['edits']] == ['e2']
    assert calls[1]['goal']['edits'][0]['spec']['source_sha256'] == result['artifact_refs'][1]['sha256']
    assert second['artifact_refs'][0] == result['artifact_refs'][0]
    book = load_workbook(second['artifact_refs'][1]['artifact'])
    assert book['预算']['B2'].value == 15 and book['预算']['C2'].value == '已确认'
    assert book['预算']['B4'].value == '=SUM(B2:B3)' and book['预算']['B2'].font.bold
    book.close()
    assert [Path(r['path']).read_bytes() for r in records] == before
    assert len(session.inspect()['completed_targets']) == 3


def test_subset_maps_output_to_original_source_id(ctx):
    session, _, _, calls = ctx
    packet = observe(session)
    first = session.handle('office_edit', arguments(packet, B2), 'edit1')
    assert first['state'] == 'verified', first
    assert first['artifact_refs'][0] is None and first['artifact_refs'][1]['artifact'].endswith('.xlsx')
    packet = observe(session, 'observe2')
    second = session.handle('office_edit', arguments(packet, WORD), 'edit2')
    assert second['state'] == 'verified', second
    assert second['artifact_refs'][1] == first['artifact_refs'][1]
    assert [e['id'] for e in calls[1]['goal']['edits']] == ['e1']


@pytest.mark.parametrize('case', ['unapproved', 'true_not_one', 'unknown_target', 'formula', 'duplicate', 'path', 'before', 'extra'])
def test_tool_cannot_expand_fixed_parent_scope(ctx, case):
    session, _, _, calls = ctx
    packet = observe(session)
    args = arguments(packet, B2)
    if case == 'unapproved': args['changes'][0]['after'] = 16
    if case == 'true_not_one': args['changes'][0]['after'] = True
    if case == 'unknown_target': args['changes'][0]['target'] = 'invented'
    if case == 'formula': args['changes'][0]['after'] = '=SUM(A1:A2)'
    if case == 'duplicate': args['changes'].append(deepcopy(args['changes'][0]))
    if case == 'path': args['changes'][0]['path'] = 'somewhere.xlsx'
    if case == 'before': args['changes'][0]['before'] = 10
    if case == 'extra': args['execute'] = True
    result = session.handle('office_edit', args, 'bad')
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert calls == [] and not list(session.root.glob('batch-*.json'))


@pytest.mark.parametrize('mode,ready', [('trial', True), ('stable', False), (None, True)])
def test_formal_qualification_required_before_dispatch(ctx, monkeypatch, mode, ready):
    session, _, _, calls = ctx
    monkeypatch.setattr(office.adapter, 'status', lambda *a: {'mode': mode, 'can_execute': ready})
    packet = observe(session)
    result = session.handle('office_edit', arguments(packet, B2), 'edit')
    assert result['code'] == 'dsh_office_formal_qualification_required'
    assert calls == [] and not list(session.root.glob('batch-*.json'))


def test_same_request_is_idempotent_but_changed_arguments_rejected(ctx):
    session, _, _, calls = ctx
    packet = observe(session)
    args = arguments(packet, B2)
    first = session.handle('office_edit', args, 'edit')
    assert session.handle('office_edit', args, 'edit') == first
    assert len(calls) == 1
    with pytest.raises(ComputerError, match='request_id_reused'):
        session.handle('office_edit', arguments(packet, WORD), 'edit')


def test_completed_location_and_stale_observation_cannot_repeat(ctx):
    session, _, _, calls = ctx
    packet = observe(session)
    args = arguments(packet, B2)
    assert session.handle('office_edit', args, 'edit')['state'] == 'verified'
    stale = session.handle('office_edit', args, 'repeat')
    assert stale['state'] == 'blocked'
    packet2 = observe(session, 'observe2')
    args['observation_id'] = packet2['observation_id']
    result = session.handle('office_edit', args, 'repeat2')
    assert result['state'] == 'blocked' and len(calls) == 1


def test_batch_limit_cannot_reset_through_observation(ctx):
    session, _, _, calls = ctx
    session.max_batches = 1
    # Bind the test's initial authorization once, before any request.
    rewrite(session.root / 'session.json', session._configuration())
    packet = observe(session)
    assert session.handle('office_edit', arguments(packet, B2), 'edit')['state'] == 'verified'
    packet = observe(session, 'observe2')
    result = session.handle('office_edit', arguments(packet, WORD), 'edit2')
    assert result['code'] == 'dsh_office_batch_limit' and len(calls) == 1


def test_adapter_exception_is_unknown_and_never_replayed(ctx, monkeypatch):
    session, _, _, calls = ctx
    def interrupted(*a, **kw):
        calls.append('attempt')
        raise OSError('interrupted after possible external effect')
    monkeypatch.setattr(office.adapter, 'execute', interrupted)
    packet = observe(session)
    args = arguments(packet, B2)
    first = session.handle('office_edit', args, 'edit')
    assert first['state'] == 'unknown' and first['effects'] == 'unknown'
    assert session.handle('office_edit', args, 'edit') == first
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        session.tool_handler({'name': 'office_observe', 'arguments': {}, 'request_id': 'later'})
    assert session.inspect()['blocked_unknown'] and calls == ['attempt']


def test_pending_intent_blocks_new_request_even_without_batch(ctx):
    session, _, _, calls = ctx
    office.records_io._save(session.root / 'requests' / '0001.intent.json', {
        'schema': 1, 'request_id': 'pending', 'name': 'office_observe', 'arguments': {}, 'call_id': None})
    assert session.handle('office_observe', {}, 'new')['state'] == 'unknown'
    assert calls == [] and session.inspect()['blocked_unknown']


def test_restart_is_read_only_and_does_not_change_receipts(ctx):
    session, records, scope, calls = ctx
    packet = observe(session)
    assert session.handle('office_edit', arguments(packet, B2), 'edit')['state'] == 'verified'
    before = inventory(session.root)
    reopened = office.OfficeSession(session.root, session.instruction, records, scope,
                                   store=session.store, task_base=session.task_base)
    assert reopened.inspect()['batch_count'] == 1
    assert reopened.handle('office_observe', {}, 'new')['code'] == 'dsh_office_restart_read_only'
    assert inventory(session.root) == before and len(calls) == 1


@pytest.mark.parametrize('which', ['selected', 'unselected'])
def test_original_source_changed_stops_before_dispatch(ctx, which):
    session, records, _, calls = ctx
    packet = observe(session)
    Path(records[1 if which == 'selected' else 0]['path']).write_bytes(b'changed')
    with pytest.raises(ComputerError, match='source_changed'):
        session.handle('office_edit', arguments(packet, B2), 'edit')
    assert calls == []


@pytest.mark.parametrize('kind', ['packet_context', 'packet_scope', 'request', 'seal', 'proof', 'artifact', 'missing_seal'])
def test_restart_rejects_changed_evidence(ctx, kind):
    session, _, _, _ = ctx
    packet = observe(session)
    result = session.handle('office_edit', arguments(packet, B2), 'edit')
    assert result['state'] == 'verified', result
    if kind.startswith('packet'):
        path = session.root / 'packets' / '0001.json'
        row = office.records_io._load(path)[0]
        if kind == 'packet_context': row['context']['files'][1]['content'][0]['value'] = 900
        else: row['sources'][1]['scope']['locations'] = [{'sheet': '预算', 'cell': 'B3'}]
        row['observation_id'] = digest({k: v for k, v in row.items() if k != 'observation_id'})
        rewrite(path, row)
    elif kind == 'request':
        path = session.root / 'requests' / '0002.intent.json'
        row = office.records_io._load(path)[0]
        row['arguments']['changes'][0]['after'] = 999
        rewrite(path, row)
    elif kind == 'seal':
        path = session.root / 'sealed-01.json'
        row = office.records_io._load(path)[0]
        row['state']['completed'][0]['after'] = 999
        rewrite(path, row)
    elif kind == 'proof':
        batch = office.records_io._load(session.root / 'batch-01.json')[0]
        path = session._session().root / 'goals' / (batch['plan']['sha256'] + '.run') / 'outcome.json'
        row = read_record(path); row['test_boundary'] = 'tampered'
        path.write_text(json.dumps(row), encoding='utf-8')
    elif kind == 'artifact': Path(result['artifact_refs'][1]['artifact']).write_bytes(b'tampered')
    else: (session.root / 'sealed-01.json').unlink()
    with pytest.raises((ValueError, AssertionError, OSError, KeyError)):
        session.inspect()


@pytest.mark.parametrize('case', ['relative', 'wrong_hash', 'duplicate_source', 'duplicate_at', 'wrong_id', 'dict_value', 'nan'])
def test_initial_parent_scope_is_bounded(ctx, tmp_path, case):
    _, records, scope, _ = ctx
    records, scope = deepcopy(records), deepcopy(scope)
    if case == 'relative': records[0]['path'] = 'relative.docx'
    if case == 'wrong_hash': records[0]['sha256'] = 'invalid'
    if case == 'duplicate_source': records[1] = deepcopy(records[0])
    if case == 'duplicate_at': scope[0]['locations'] *= 2
    if case == 'wrong_id': scope[0]['source_id'] = 'anything'
    if case == 'dict_value': scope[0]['locations'][0]['allowed_after'] = [{'code': 'run'}]
    if case == 'nan': scope[0]['locations'][0]['allowed_after'] = [float('nan')]
    with pytest.raises(ComputerError, match='scope_invalid'):
        office.OfficeSession(tmp_path / 'invalid', 'test', records, scope)


def test_tool_handler_raises_unknown_to_stop_upper_loop(ctx, monkeypatch):
    session, _, _, _ = ctx
    packet = observe(session)
    monkeypatch.setattr(office.adapter, 'execute', lambda *a, **kw: {'outcome': {'ok': False}, 'proof': None})
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        session.tool_handler({'name': 'office_edit', 'arguments': arguments(packet, B2), 'request_id': 'edit'})


@pytest.mark.parametrize('damage', ['context', 'invalid_json', 'missing_field'])
def test_unused_packet_integrity_failure_latches_and_stops_all_later_tools(ctx, damage):
    session, _, _, calls = ctx
    packet = observe(session)
    path = session.root / 'packets' / '0001.json'
    row = office.records_io._load(path)[0]
    args = arguments(packet, B2)
    if damage == 'invalid_json':
        path.write_text('{invalid json', encoding='utf-8')
    else:
        if damage == 'context': row['context']['files'][1]['content'][0]['value'] = 900
        else: del row['sources'][0]['root']
        row['observation_id'] = digest({k: v for k, v in row.items() if k != 'observation_id'})
        rewrite(path, row)
        args['observation_id'] = row['observation_id']
    with pytest.raises(ComputerError, match='integrity_failure'):
        session.tool_handler({'name': 'office_edit', 'arguments': args, 'request_id': 'edit'})
    reply = office.records_io._load(session.root / 'requests' / '0002.result.json')[0]['result']
    assert reply['effects'] == 'none' and reply['fatal'] is True and calls == []
    with pytest.raises(ComputerError, match='integrity_failure'):
        session.handle('office_observe', {}, 'later')
    with pytest.raises(ComputerError, match='integrity_failure'):
        session.inspect()


def test_integer_one_authorization_does_not_authorize_boolean_true(ctx):
    session, _, _, calls = ctx
    session.scope[1]['locations'][0]['allowed_after'] = [1]
    rewrite(session.root / 'session.json', session._configuration())
    packet = observe(session)
    args = arguments(packet, B2)
    args['changes'][0]['after'] = True
    result = session.handle('office_edit', args, 'bad')
    assert result['code'] == 'dsh_office_value_outside_scope' and calls == []


def test_scope_allowing_formula_text_still_uses_original_edit_validator(ctx):
    session, _, _, calls = ctx
    session.scope[1]['locations'][0]['allowed_after'] = ['=SUM(A1:A2)']
    rewrite(session.root / 'session.json', session._configuration())
    packet = observe(session)
    result = session.handle('office_edit', arguments(packet, B2), 'bad')
    assert result['code'] == 'edit_formula_target_forbidden' and calls == []


def test_formula_location_is_read_only_even_if_parent_selected_it(ctx):
    session, _, _, calls = ctx
    session.scope[1]['locations'][0]['at']['cell'] = 'B4'
    rewrite(session.root / 'session.json', session._configuration())
    packet = observe(session)
    row = next(row for row in packet['context']['files'][1]['content'] if row['at']['cell'] == 'B4')
    assert row['editable'] is False and 'target' not in row
    assert row['value'] == {'formula': '=SUM(B2:B3)'} and calls == []


def test_record_limit_is_checked_before_packet_is_written(ctx, monkeypatch):
    session, _, _, _ = ctx
    monkeypatch.setattr(office, 'RECORD_LIMIT', 1300)
    result = session.handle('office_observe', {}, 'observe')
    assert result['code'] == 'dsh_office_record_limit' and result['effects'] == 'none'
    assert not list((session.root / 'packets').glob('*.json'))


def test_same_observation_call_uses_same_durable_reply(ctx):
    session, _, _, _ = ctx
    first = observe(session)
    before = inventory(session.root)
    assert session.handle('office_observe', {}, 'observe') == first
    assert inventory(session.root) == before


def test_legacy_instruction_echo_reply_remains_readable_without_reobserving(ctx, monkeypatch):
    session, records, scope, _ = ctx
    current = session._observe
    def legacy(args, state):
        result = current(args, state)
        result['context']['instruction'] = session.instruction
        return result
    monkeypatch.setattr(session, '_observe', legacy)
    first = observe(session)
    reopened = office.OfficeSession(session.root, session.instruction, records, scope,
                                    task_base=session.task_base, store=session.store)
    before = inventory(session.root)
    monkeypatch.setattr(office, 'snapshot_edit_source', lambda *a: pytest.fail('unexpected reobserve'))
    assert reopened.handle('office_observe', {}, 'observe') == first
    assert reopened.inspect()['blocked_unknown'] is False
    assert inventory(session.root) == before


def test_actual_upstream_registers_complete_desktop_and_office_schemas():
    from agent_service import dsh_direct, dsh_runtime

    calls = []
    def model(payload):
        calls.append(payload)
        assert [m['content'] for m in payload['messages'] if m['role'] == 'user'] == [
            [{'type': 'text', 'text': 'Validate complete tool registration only.'}]]
        assert {tool['name'] for tool in payload['tools']} == {
            'desktop_observe', 'desktop_step', 'office_observe', 'office_edit'}
        return {'turn': {'type': 'text', 'text': 'Offline registration complete.'}}

    result = dsh_runtime.DSHProcess(dsh_runtime.runtime_spec()).run({
        'task': 'Validate complete tool registration only.', 'system': 'Use bounded tools.',
        'model': 'offline-fake', 'max_steps': 1,
        'tool_specs': dsh_direct.DIRECT_TOOL_SPECS + office.TOOL_SPECS}, model,
        lambda _: pytest.fail('Registration test must not execute a tool'), timeout_seconds=15)
    assert result['status'] == 'completed' and result['model_calls'] == 1
    assert result['tool_calls'] == 0 and len(calls) == 1


def rewrite(path, value):
    path.write_text(json.dumps({'schema': 1, 'payload': value, 'sha256': digest(value)}, ensure_ascii=False), encoding='utf-8')


def inventory(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob('*') if p.is_file()}


def reviewed(ctx, callback):
    old, records, scope, calls = ctx
    scope = [{'source_id': row['source_id'], 'locations': [{'at': deepcopy(loc['at'])}
             for loc in row['locations']]} for row in scope]
    session = office.OfficeSession(old.root.parent / 'reviewed', old.instruction, records, scope,
                                  task_base=old.task_base, store=old.store,
                                  review_mode=True, review=callback)
    return session, calls


def proposal(packet, value=81, position=B2):
    file_id, at_sha = position
    target = next(row['target'] for file in packet['context']['files'] if file['file'] == file_id
                  for row in file['content'] if digest(row['at']) == at_sha)
    return {'observation_id': packet['observation_id'], 'changes': [{'target': target, 'after': value}]}


def test_reviewed_values_are_proposed_then_exact_diff_approved(ctx):
    from agent_service.computer_agent import describe
    seen = []
    def approve(plan):
        assert ctx[3] == []
        assert '81' in describe(plan)
        seen.append(deepcopy(plan))
        approval = plan['sha256']
        plan['goal']['edits'][0]['spec']['changes'][0]['after'] = 999
        return approval
    session, calls = reviewed(ctx, approve)
    packet = observe(session)
    assert all('allowed_after' not in row for f in packet['context']['files'] for row in f['content'])
    assert session._configuration()['schema'] == 2
    assert session.handle('office_edit', proposal(packet), 'edit')['state'] == 'verified'
    assert len(calls) == len(seen) == 1
    assert calls[0] == seen[0]
    review = office.records_io._load(session.root / 'review-01.json')[0]
    batch = office.records_io._load(session.root / 'batch-01.json')[0]
    assert batch['review_sha256'] == digest(review)
    assert review['approval'] == batch['plan']['sha256']
    assert session.inspect()['batch_count'] == 1


@pytest.mark.parametrize('answer', [None, True, '0' * 64, {'proof': 'fake executor result'}])
def test_reviewed_rejection_and_invalid_approval_have_no_effect(ctx, answer):
    session, calls = reviewed(ctx, lambda plan: answer)
    packet = observe(session)
    args = proposal(packet)
    result = session.handle('office_edit', args, 'edit')
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert result['code'] == ('dsh_office_review_rejected' if answer is None else 'dsh_office_approval_required')
    assert session.handle('office_edit', args, 'edit') == result
    assert not session.inspect()['blocked_unknown']
    assert calls == [] and not list(session.root.glob('batch-*.json'))
    assert office.records_io._load(session.root / 'review-01.json')[0]['approval'] is None


def test_reviewed_cancel_while_waiting_is_known_none(ctx):
    stopped = [False]
    def cancel(plan):
        stopped[0] = True
        return plan['sha256']
    session, calls = reviewed(ctx, cancel)
    session.stop = lambda: stopped[0]
    result = session.handle('office_edit', proposal(observe(session)), 'edit')
    assert result['code'] == 'dsh_office_cancelled' and result['effects'] == 'none'
    assert not session.inspect()['blocked_unknown'] and calls == []


@pytest.mark.parametrize('change', ['source', 'qualification', 'expiry'])
def test_reviewed_rechecks_after_approval_before_dispatch(ctx, monkeypatch, change):
    def approve(plan):
        if change == 'source': Path(ctx[1][0]['path']).write_bytes(b'changed while awaiting approval')
        elif change == 'qualification':
            monkeypatch.setattr(office.adapter, 'status', lambda *a: {'mode': 'disabled', 'can_execute': False})
        else:
            def expired(plan): raise ComputerError('edit_adapter_preview_expired')
            monkeypatch.setattr(office.adapter, '_fresh', expired)
        return plan['sha256']
    session, calls = reviewed(ctx, approve)
    result = session.handle('office_edit', proposal(observe(session)), 'edit')
    assert result['effects'] == 'none' and result['state'] == 'blocked'
    assert result['code'] == {'source': 'dsh_office_source_changed',
                              'qualification': 'dsh_office_formal_qualification_required',
                              'expiry': 'edit_adapter_preview_expired'}[change]
    assert calls == [] and not list(session.root.glob('batch-*.json'))
    if change != 'source': assert not session.inspect()['blocked_unknown']
    else: assert result['fatal'] is True


@pytest.mark.parametrize('value', [True, None, '任意明确新文字', 81.5])
def test_reviewed_json_scalars_preserve_exact_type(ctx, value):
    session, calls = reviewed(ctx, lambda plan: plan['sha256'])
    result = session.handle('office_edit', proposal(observe(session), value), 'edit')
    assert result['state'] == 'verified', result
    after = calls[0]['goal']['edits'][0]['spec']['changes'][0]['after']
    assert type(after) is type(value) and after == value


@pytest.mark.parametrize('value', [{'code': 'run'}, ['x'], '=SUM(A1:A2)'])
def test_reviewed_unsupported_values_never_reach_review_or_executor(ctx, value):
    session, calls = reviewed(ctx, lambda plan: pytest.fail('invalid proposal shown for approval'))
    result = session.handle('office_edit', proposal(observe(session), value), 'edit')
    assert result['effects'] == 'none' and calls == []
    assert not list(session.root.glob('review-*.json'))


def test_reviewed_completed_targets_cannot_repeat_and_sources_chain(ctx):
    session, calls = reviewed(ctx, lambda plan: plan['sha256'])
    packet = observe(session)
    args = proposal(packet)
    assert session.handle('office_edit', args, 'edit')['state'] == 'verified'
    latest = observe(session, 'observe2')
    old = next(row for row in latest['context']['files'][1]['content'] if row['at']['cell'] == 'B2')
    assert old['completed'] and not old['editable'] and 'target' not in old
    args['observation_id'] = latest['observation_id']
    assert session.handle('office_edit', args, 'repeat')['effects'] == 'none'
    assert session.handle('office_edit', proposal(latest, '第二批', C2), 'edit2')['state'] == 'verified'
    assert len(calls) == 2 and session.inspect()['batch_count'] == 2
    assert calls[1]['goal']['edits'][0]['spec']['source_sha256'] != ctx[1][1]['sha256']


def test_reviewed_rejection_then_new_request_scans_historical_state(ctx):
    answers = [None]
    session, calls = reviewed(ctx, lambda plan: answers.pop() if answers else plan['sha256'])
    packet = observe(session)
    assert session.handle('office_edit', proposal(packet), 'reject')['effects'] == 'none'
    assert session.handle('office_edit', proposal(packet), 'accept')['state'] == 'verified'
    assert session.inspect()['batch_count'] == 1 and len(calls) == 1


def test_reviewed_restart_is_read_only_without_callback(ctx):
    session, calls = reviewed(ctx, lambda plan: plan['sha256'])
    assert session.handle('office_edit', proposal(observe(session)), 'edit')['state'] == 'verified'
    before = inventory(session.root)
    reopened = office.OfficeSession(session.root, session.instruction, session.records, session.scope,
                                   task_base=session.task_base, store=session.store, review_mode=True)
    assert reopened.inspect()['contract'] == office.REVIEW_CONTRACT
    assert reopened.handle('office_observe', {}, 'new')['code'] == 'dsh_office_restart_read_only'
    assert inventory(session.root) == before and len(calls) == 1


def test_reviewed_missing_callback_cannot_auto_approve(ctx):
    session, calls = reviewed(ctx, None)
    result = session.handle('office_edit', proposal(observe(session)), 'edit')
    assert result['code'] == 'dsh_office_review_required' and result['effects'] == 'none'
    assert calls == [] and not session.inspect()['blocked_unknown']


def test_reviewed_abnormal_loss_while_waiting_remains_unknown(ctx):
    def crash(plan): raise KeyboardInterrupt('simulated process loss')
    session, calls = reviewed(ctx, crash)
    with pytest.raises(KeyboardInterrupt):
        session.handle('office_edit', proposal(observe(session)), 'edit')
    assert session.inspect()['blocked_unknown'] and calls == []
    assert session.handle('office_observe', {}, 'later')['effects'] == 'unknown'


@pytest.mark.parametrize('damage', ['approval', 'request', 'state', 'missing'])
def test_reviewed_scan_rejects_changed_approval_evidence(ctx, damage):
    session, _ = reviewed(ctx, lambda plan: plan['sha256'])
    assert session.handle('office_edit', proposal(observe(session)), 'edit')['state'] == 'verified'
    path = session.root / 'review-01.json'
    row = office.records_io._load(path)[0]
    if damage == 'missing': path.unlink()
    else:
        if damage == 'approval': row['approval'] = '0' * 64
        elif damage == 'request': row['request_sha256'] = '0' * 64
        else: row['state_sha256'] = '0' * 64
        rewrite(path, row)
    with pytest.raises(ComputerError, match='evidence_changed'): session.inspect()


def test_fixed_and_reviewed_scopes_are_distinct_contracts(ctx, tmp_path):
    session, records, fixed_scope, calls = ctx
    assert session._configuration()['schema'] == 1
    assert session._configuration()['contract'] == office.CONTRACT
    with pytest.raises(ComputerError, match='scope_invalid'):
        office.OfficeSession(tmp_path / 'wrong-mode', 'test', records, fixed_scope, review_mode=True)
    with pytest.raises(ComputerError, match='input_invalid'):
        office.OfficeSession(tmp_path / 'implicit-review', 'test', records, fixed_scope, review=lambda p: p['sha256'])
    reviewed_session, _ = reviewed(ctx, None)
    with pytest.raises(ComputerError, match='scope_invalid'):
        office.OfficeSession(tmp_path / 'no-review-values', 'test', records, reviewed_session.scope)
    assert calls == []
