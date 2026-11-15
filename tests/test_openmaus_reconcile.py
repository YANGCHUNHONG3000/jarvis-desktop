"""Offline reconciliation contracts; synthetic evidence never certifies real work."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from agent_service import openmaus_dispatch as dispatch, openmaus_reconcile as reconcile
from test_openmaus_dispatch import candidate, prepared, put
from test_openmaus_retry import rejected


def update(path, mutate):
    value = json.loads(path.read_text('utf-8'))
    mutate(value)
    put(path, value)


def save_rpc(r, index, value):
    path = r.p.root / 'mcp' / ('rpc-%04d-response.json' % index)
    update(path, lambda response: response['result'].update(
        content=[{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}]))


def persist(r, *, complete):
    p = r.p
    home = p.runtime_root / 'home/.openmausbot'
    targets = dispatch._read(p.root / 'targets.json')
    messages = deepcopy(r.observation['messages'])
    for index, message in enumerate(messages):
        message['parentId'] = messages[index - 1]['id'] if index else None
    messages[0].update(sendId=p.job['marker'], requestPending=not complete)
    messages[1]['requestMessageId'] = messages[0]['id']
    messages[2]['turnSucceeded'] = complete
    if complete:
        messages[1].update(turnTerminal=True, turnSucceeded=True)
    put(home / 'bots.json', [{'id': targets['bot_id'], 'threadId': targets['task_id'],
        'modelSelection': r.observation['target']['modelSelection'],
        'tasks': [{'threadId': targets['task_id'], 'usage': r.observation['target']['tasks'][0]['usage']}]}])
    db = sqlite3.connect(home / 'messages.db')
    try:
        db.executescript('DROP TABLE IF EXISTS messages; DROP TABLE IF EXISTS thread_state;'
            'CREATE TABLE messages(thread_id TEXT,id TEXT,at INTEGER,role TEXT,kind TEXT,text TEXT,json TEXT);'
            'CREATE TABLE thread_state(thread_id TEXT,active_leaf_id TEXT);')
        for message in messages:
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?)', (targets['task_id'], message['id'],
                message['at'], message['role'], message['kind'], message.get('text'), json.dumps(message)))
        db.execute('INSERT INTO thread_state VALUES(?,?)', (targets['task_id'], messages[-1]['id']))
        db.commit()
    finally:
        db.close()
    error = 'error: upstream HTTP 400: {"error":{"code":"gateway_request_not_armed"}}'
    assignment = {'id': 'offline-assignment', 'rootId': 'offline-assignment',
        'status': 'completed' if complete else 'failed', 'finishedAt': 120,
        'brief': p.job['prompt'], 'executions': 1, 'restarts': 0,
        'assignee': {'botId': targets['bot_id'], 'destination': {'kind': 'standing_thread',
                                                                'threadId': targets['task_id']}},
        'outcome': 'done' if complete else 'provider_error',
        'evidence': {'toolCalls': 0, 'okToolCalls': 0, 'errors': [] if complete else [error]},
        'result': messages[1]['text'] if complete else 'Upstream HTTP 400: {"error":{"code":'
            '"gateway_request_not_armed"}}. No tool calls were seen before it stopped.'}
    db = sqlite3.connect(home / 'runtime.db')
    try:
        db.executescript('DROP TABLE IF EXISTS assignments; CREATE TABLE assignments('
            'id TEXT,root_id TEXT,parent_id TEXT,status TEXT,requester_thread_id TEXT,'
            'assignee_bot_id TEXT,assignee_thread_id TEXT,finished_at INTEGER,json TEXT);')
        db.execute('INSERT INTO assignments VALUES(?,?,?,?,?,?,?,?,?)', ('offline-assignment',
            'offline-assignment', None, assignment['status'], targets['task_id'], targets['bot_id'],
            targets['task_id'], 120, json.dumps(assignment)))
        db.commit()
    finally:
        db.close()


@pytest.fixture
def original(rejected):
    """Make stopped original schema from synthetic pytest-only upstream fixtures."""
    r, p = rejected, rejected.p
    shutil.move(str(p.runtime_root), str(p.root / 'runtime'))
    p.runtime_root = p.root / 'runtime'
    shutil.move(str(p.runtime_root / 'mcp-fixture'), str(p.root / 'mcp'))
    shutil.move(str(p.gateway), str(p.root / 'gateway'))
    p.gateway = p.root / 'gateway'
    update(p.root / 'process.json', lambda value: value.update(runtime_root=str(p.runtime_root)))
    update(p.gateway / 'started.json', lambda value: value.update(automatic_tasks=False))
    update(p.root / 'dispatch-intent.json', lambda value: value.update(
        runtime_root=str(p.runtime_root), gateway_root=str(p.gateway), mcp_evidence=str(p.root / 'mcp'),
        gateway_start_sha256=sha256((p.gateway / 'started.json').read_bytes()).hexdigest()))
    update(p.root / 'dispatched.json', lambda value: value.update(messageId='offline-user', at=100))
    for index, message in enumerate(r.observation['messages']):
        message.update(id=['offline-user', 'offline-reply', 'offline-digest'][index], at=100 + index * 10)
    r.observation['hasMore'] = False
    put(r.observation_path, r.observation)
    save_rpc(r, 5, dispatch._read(p.root / 'dispatched.json'))
    save_rpc(r, 6, r.observation)
    persist(r, complete=False)
    return r


@pytest.fixture
def completed(original):
    r, p = original, original.p
    value = candidate(p.job)
    text = dispatch._bytes(value).decode('utf-8')
    r.observation.update(status='settled', state='completed')
    r.observation['messages'][1] = {'id': 'offline-reply', 'at': 110, 'role': 'bot', 'kind': 'text', 'text': text}
    r.observation['messages'][2]['text'] = '[digest] offline fixture only'
    r.observation['target']['tasks'][0]['usage'] = {'input': 12, 'output': 3, 'turns': 1}
    r.observation['job'].update(state='completed', roots=['offline-assignment'], nodes=[{'id': 'offline-assignment'}])
    put(r.observation_path, r.observation)
    save_rpc(r, 6, r.observation)
    messages = {'taskId': 'offline-task', 'hasMore': False, 'messages': r.observation['messages']}
    put(p.root / 'returned.json', {'schema': 1, 'job_sha256': dispatch.workflow._hash(p.job),
        'targets': dispatch._read(p.root / 'targets.json'), 'candidate': value,
        'candidate_sha256': dispatch.workflow._hash(value), 'messages': messages,
        'observation': str(r.observation_path),
        'observation_sha256': sha256(r.observation_path.read_bytes()).hexdigest()})
    put(p.root / 'mcp/rpc-0007-intent.json', {'id': 7, 'method': 'tools/call', 'params': {
        'name': 'get_bot_messages', 'arguments': {'bot_id': 'offline-bot', 'task_id': 'offline-task', 'limit': 20}}})
    put(p.root / 'mcp/rpc-0007-response.json', {'id': 7, 'result': {'content': [
        {'type': 'text', 'text': json.dumps(messages, ensure_ascii=False)}]}})
    response = {'choices': [{'message': {'content': text}}]}
    put(p.gateway / 'call-01/response.json', response)
    request = {'model': 'jarvis-development', 'messages': [{'role': 'user', 'content': p.job['prompt']}]}
    request_hash = sha256(dispatch._bytes(request)).hexdigest()
    put(p.gateway / 'call-01/intent.json', {'proof_kind': 'production', 'request': request,
                                         'request_sha256': request_hash})
    usage = {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15}
    reservation = p.ledger.reserve(100, request_hash)
    p.ledger.settle(reservation, 50, usage)
    db = sqlite3.connect(p.ledger.path)
    try:
        db.row_factory = sqlite3.Row
        row = dict(db.execute('SELECT * FROM reservations WHERE id=?', (reservation,)).fetchone())
    finally:
        db.close()
    put(p.gateway / 'call-01/result.json', {'proof_kind': 'production', 'state': 'completed',
        'request_sha256': request_hash, 'ledger_row': row, 'last_call': {'reservation_id': reservation,
        'state': 'settled', 'charged_micro': 50, 'provider': 'openai', 'model': 'offline-model',
        'returned_model': 'offline-model', 'usage': usage},
        'response_sha256': sha256((p.gateway / 'call-01/response.json').read_bytes()).hexdigest(),
        'cloud_result_sha256': sha256(dispatch._bytes(value)).hexdigest()})
    update(p.gateway / 'stopped.json', lambda value: value.update(calls_claimed=1))
    persist(r, complete=True)
    return r


def invoke(r, evidence_root=None):
    return reconcile.inspect_original(r.p.root, r.p.base, r.p.store, evidence_root)


def snapshot(paths):
    return {str(path): (sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for root in paths for path in ([root] if root.is_file() else root.rglob('*')) if path.is_file()}


@pytest.mark.parametrize('fixture,state', [('original', 'reconciled_failed'), ('completed', 'reconciled_completed')])
def test_original_failure_and_completion_are_readonly(request, fixture, state, monkeypatch):
    r = request.getfixturevalue(fixture)
    import subprocess
    from agent_service import openmaus_gateway
    def forbidden(*_args, **_kwargs):
        raise AssertionError('No process, API, dispatcher, admission or retry may be called')
    for module, name in [(subprocess, 'Popen'), (openmaus_gateway, 'CloudClient'),
                         (openmaus_gateway, 'DevelopmentGateway'), (dispatch, 'dispatch'),
                         (dispatch, 'collect'), (dispatch, 'admit'), (dispatch, 'prepare_rejected_retry')]:
        monkeypatch.setattr(module, name, forbidden)
    paths = [r.p.root, r.p.task, r.p.store, r.p.ledger.path]
    before = snapshot(paths)
    result = invoke(r)
    assert result['state'] == state, result['reason_code']
    assert result['can_dispatch'] is result['automatic_tasks'] is result['upstream_started'] is False
    assert result['api_calls'] == 0 and result['persistent']['messages'] == 3
    assert snapshot(paths) == before
    assert invoke(r)['state'] == state


@pytest.mark.parametrize('change', [
    'source', 'claim', 'runtime', 'guard', 'config', 'dispatch-job', 'dispatch-runtime',
    'target-send', 'target-task', 'send-message', 'process-missing', 'process-pid', 'process-auto',
    'gateway-auto', 'gateway-unknown', 'gateway-running', 'gateway-count', 'gateway-start',
    'observation-extra', 'observation-missing', 'observation-target', 'rpc-missing', 'rpc-extra',
    'rpc-send-text', 'rpc-wrong-tool', 'home-missing', 'home-task', 'home-model', 'db-missing',
    'db-user-text', 'db-send-id', 'db-pending', 'db-bot-text', 'db-parent', 'db-extra', 'db-leaf',
    'assignment-unknown', 'assignment-bot', 'assignment-brief', 'assignment-result',
    'assignment-restarts', 'assignment-extra', 'returned-candidate', 'returned-missing',
    'paid-response', 'paid-intent', 'paid-unknown', 'paid-missing', 'paid-test-double',
    'paid-usage', 'ledger-charge', 'ledger-unsettled', 'ledger-usage', 'unknown-second-call'])
def test_changed_missing_and_unknown_evidence_never_permits_replay(completed, change):
    r, p = completed, completed.p
    home = p.runtime_root / 'home/.openmausbot'
    if change == 'source':
        p.source['sha256'] = '0' * 64
    elif change == 'claim':
        put(next((p.store / 'openmaus-dispatch-claims').glob('*.json')), {'root': 'other'})
    elif change == 'runtime':
        (p.runtime_root / 'package/dist-server/index.js').write_bytes(b'changed')
    elif change == 'guard':
        (p.runtime_root / 'openmaus_node_guard.cjs').write_bytes(b'changed')
    elif change == 'config':
        update(home / 'config.json', lambda value: value.update(unknown_setting=True))
    elif change.startswith('dispatch-'):
        field = 'job_sha256' if change == 'dispatch-job' else 'runtime_root'
        update(p.root / 'dispatch-intent.json', lambda value: value.update({field: 'changed'}))
    elif change.startswith('target-'):
        field = 'send_id' if change == 'target-send' else 'task_id'
        update(p.root / 'targets.json', lambda value: value.update({field: 'other'}))
    elif change == 'send-message':
        update(p.root / 'dispatched.json', lambda value: value.update(messageId='other'))
    elif change == 'process-missing':
        (p.root / 'process-stopped.json').unlink()
    elif change == 'process-pid':
        update(p.root / 'process-stopped.json', lambda value: value.update(pid=8))
    elif change == 'process-auto':
        update(p.root / 'process.json', lambda value: value.update(automatic_tasks=True))
    elif change.startswith('gateway-'):
        if change == 'gateway-start':
            update(p.gateway / 'started.json', lambda value: value.update(request_text_sha256='0' * 64))
        else:
            field, val = {'gateway-auto': ('automatic_tasks', True), 'gateway-unknown': ('unknown', True),
                          'gateway-running': ('state', 'running'), 'gateway-count': ('calls_claimed', 2)}[change]
            update(p.gateway / 'stopped.json', lambda value: value.update({field: val}))
    elif change == 'observation-extra':
        put(p.root / 'observation-other.json', r.observation)
    elif change == 'observation-missing':
        r.observation_path.unlink()
    elif change == 'observation-target':
        update(r.observation_path, lambda value: value.update(targetId='other'))
    elif change == 'rpc-missing':
        (p.root / 'mcp/rpc-0005-response.json').unlink()
    elif change == 'rpc-extra':
        put(p.root / 'mcp/rpc-0008-intent.json', {'id': 8})
    elif change in {'rpc-send-text', 'rpc-wrong-tool'}:
        def mutate(value):
            if change == 'rpc-send-text':
                value['params']['arguments']['text'] += 'changed'
            else:
                value['params']['name'] = 'other_tool'
        update(p.root / 'mcp/rpc-0005-intent.json', mutate)
    elif change == 'home-missing':
        (home / 'bots.json').unlink()
    elif change in {'home-task', 'home-model'}:
        def mutate(value):
            value[0]['threadId' if change == 'home-task' else 'modelSelection'] = 'other'
        update(home / 'bots.json', mutate)
    elif change == 'db-missing':
        (home / 'messages.db').unlink()
    elif change.startswith('db-'):
        db = sqlite3.connect(home / 'messages.db')
        try:
            if change == 'db-extra':
                db.execute("INSERT INTO messages SELECT thread_id,'extra',at+100,role,kind,text,json FROM messages LIMIT 1")
            elif change == 'db-leaf':
                db.execute("UPDATE thread_state SET active_leaf_id='other'")
            else:
                message_id = 'offline-user' if change in {'db-user-text', 'db-send-id', 'db-pending'} else 'offline-reply'
                message = json.loads(db.execute('SELECT json FROM messages WHERE id=?', (message_id,)).fetchone()[0])
                key, val = {'db-user-text': ('text', 'other'), 'db-send-id': ('sendId', 'other'),
                            'db-pending': ('requestPending', True), 'db-bot-text': ('text', 'other'),
                            'db-parent': ('parentId', 'other')}[change]
                message[key] = val
                db.execute('UPDATE messages SET json=? WHERE id=?', (json.dumps(message), message_id))
            db.commit()
        finally:
            db.close()
    elif change.startswith('assignment-'):
        db = sqlite3.connect(home / 'runtime.db')
        try:
            if change == 'assignment-extra':
                db.execute('INSERT INTO assignments SELECT * FROM assignments')
            elif change == 'assignment-bot':
                db.execute("UPDATE assignments SET assignee_bot_id='other'")
            else:
                value = json.loads(db.execute('SELECT json FROM assignments').fetchone()[0])
                key, val = {'assignment-unknown': ('status', 'unknown'), 'assignment-brief': ('brief', 'other'),
                            'assignment-result': ('result', 'other'), 'assignment-restarts': ('restarts', 1)}[change]
                value[key] = val
                db.execute('UPDATE assignments SET json=?', (json.dumps(value),))
            db.commit()
        finally:
            db.close()
    elif change == 'returned-candidate':
        update(p.root / 'returned.json', lambda value: value['candidate'].update(effect='other'))
    elif change == 'returned-missing':
        (p.root / 'returned.json').unlink()
    elif change.startswith('paid-'):
        call = p.gateway / 'call-01'
        if change == 'paid-response':
            (call / 'response.json').write_bytes((call / 'response.json').read_bytes() + b' ')
        elif change == 'paid-intent':
            update(call / 'intent.json', lambda value: value['request']['messages'][0].update(content='other'))
        elif change == 'paid-unknown':
            put(call / 'unknown.json', {'state': 'unknown'})
        elif change == 'paid-missing':
            (call / 'result.json').unlink()
        elif change == 'paid-test-double':
            update(call / 'result.json', lambda value: value.update(proof_kind='test_double'))
        else:
            update(call / 'result.json', lambda value: value['last_call']['usage'].update(total_tokens=99))
    elif change.startswith('ledger-'):
        db = sqlite3.connect(p.ledger.path)
        try:
            db.execute({'ledger-charge': 'UPDATE reservations SET charge_micro=51',
                        'ledger-unsettled': 'UPDATE reservations SET settled_at=NULL,settled_day=NULL,'
                            'charge_micro=NULL,usage_json=NULL',
                        'ledger-usage': "UPDATE reservations SET usage_json='{}'"}[change])
            db.commit()
        finally:
            db.close()
    else:
        put(p.gateway / 'call-02/intent.json', {'state': 'pending'})
        update(p.gateway / 'stopped.json', lambda value: value.update(calls_claimed=2))
    before = snapshot([p.root, p.task, p.store, p.ledger.path])
    result = invoke(r)
    assert result['state'] == 'blocked', change
    assert result['can_dispatch'] is False and result['api_calls'] == 0
    assert snapshot([p.root, p.task, p.store, p.ledger.path]) == before


def test_receipt_is_new_and_independent(completed, tmp_path):
    r = completed
    before = snapshot([r.p.root, r.p.task, r.p.store, r.p.ledger.path])
    result = invoke(r, tmp_path / 'new-evidence')
    receipt = dispatch._read(result['receipt'])
    assert receipt['state'] == 'reconciled_completed' and receipt['can_dispatch'] is False
    assert snapshot([r.p.root, r.p.task, r.p.store, r.p.ledger.path]) == before
    with pytest.raises(reconcile.ReconcileError, match='receipt_location_invalid'):
        invoke(r, tmp_path / 'new-evidence')


@pytest.mark.parametrize('location', ['job', 'task', 'store', 'ancestor'])
def test_receipt_cannot_write_into_protected_roots(completed, location):
    r, p = completed, completed.p
    target = {'job': p.root / 'new', 'task': p.task / 'new', 'store': p.store / 'new',
              'ancestor': p.root.parent}[location]
    before = snapshot([p.root, p.task, p.store, p.ledger.path])
    with pytest.raises(reconcile.ReconcileError, match='receipt_location_invalid'):
        invoke(r, target)
    assert snapshot([p.root, p.task, p.store, p.ledger.path]) == before


def test_original_rejection_with_paid_or_unknown_call_stays_blocked(original):
    r = original
    put(r.p.gateway / 'call-01/intent.json', {'state': 'unknown'})
    result = invoke(r)
    assert result['state'] == 'blocked' and result['can_dispatch'] is False


def test_database_wal_is_read_from_copy_without_source_shm_writes(completed):
    r = completed
    path = r.p.runtime_root / 'home/.openmausbot/messages.db'
    connection = sqlite3.connect(path)
    try:
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('UPDATE messages SET at=at')
        connection.commit()
        before = snapshot([r.p.root, r.p.ledger.path])
        assert invoke(r)['state'] == 'reconciled_completed'
        assert snapshot([r.p.root, r.p.ledger.path]) == before
    finally:
        connection.close()


def test_changes_during_read_block_result(completed, monkeypatch):
    r = completed
    original = reconcile._Files.check
    def changed(files):
        put(r.p.gateway / 'call-02/unknown.json', {'state': 'unknown'})
        original(files)
    monkeypatch.setattr(reconcile._Files, 'check', changed)
    assert invoke(r)['state'] == 'blocked'


def test_unrelated_unknown_ledger_holds_are_preserved_and_do_not_authorize_replay(completed):
    r = completed
    r.p.ledger.reserve(100, 'e' * 64)
    before = snapshot([r.p.ledger.path])
    result = invoke(r)
    assert result['state'] == 'reconciled_completed' and result['can_dispatch'] is False
    assert snapshot([r.p.ledger.path]) == before


def test_fresh_reply_needs_no_admission_and_existing_admission_is_checked(completed):
    r, p = completed, completed.p
    result = invoke(r)
    assert result['state'] == 'reconciled_completed'
    assert result['admission'] == {'state': 'awaiting_admission', 'proposal_digest': None}
    returned = dispatch._read(p.root / 'returned.json')
    put(p.root / 'admitted.json', {'job_sha256': dispatch.workflow._hash(p.job),
        'candidate_sha256': returned['candidate_sha256'],
        'gateway_call': dispatch._read(p.gateway / 'call-01/result.json'),
        'proposal_digest': 'a' * 64, 'tests_claimed': False, 'enabled': False})
    result = invoke(r)
    assert result['state'] == 'reconciled_completed'
    assert result['admission'] == {'state': 'admitted', 'proposal_digest': 'a' * 64}
    update(p.root / 'admitted.json', lambda value: value.update(candidate_sha256='0' * 64))
    assert invoke(r)['state'] == 'blocked'


def test_default_result_is_stable_without_time_or_temporary_paths(completed):
    first, second = invoke(completed), invoke(completed)
    assert first == second
    assert 'jarvis-openmaus-reconcile-' not in json.dumps(first)


def multiple_waits(r, count=2):
    p = r.p
    final_wait = dispatch._read(p.root / 'mcp/rpc-0006-response.json')
    final_request = dispatch._read(p.root / 'mcp/rpc-0006-intent.json')
    transcript = dispatch._read(p.root / 'mcp/rpc-0007-response.json')
    transcript_request = dispatch._read(p.root / 'mcp/rpc-0007-intent.json')
    for index in range(count - 1):
        waiting = deepcopy(r.observation)
        waiting.update(state='timed-out', status='timed-out')
        waiting['messages'] = waiting['messages'][:1]
        waiting['job']['conversation'].update(busy=True)
        put(p.root / ('observation-wait-%02d.json' % index), waiting)
        number = 6 + index
        request = deepcopy(final_request)
        request['id'] = number
        put(p.root / ('mcp/rpc-%04d-intent.json' % number), request)
        put(p.root / ('mcp/rpc-%04d-response.json' % number), {'id': number, 'result': {'content': [
            {'type': 'text', 'text': json.dumps(waiting, ensure_ascii=False)}]}})
    final_number = 5 + count
    for number, request, response in [(final_number, final_request, final_wait),
                                       (final_number + 1, transcript_request, transcript)]:
        request['id'] = response['id'] = number
        put(p.root / ('mcp/rpc-%04d-intent.json' % number), request)
        put(p.root / ('mcp/rpc-%04d-response.json' % number), response)


@pytest.mark.parametrize('count', [2, 5])
def test_bounded_multiple_waits_preserve_original_success(completed, count):
    multiple_waits(completed, count)
    before = snapshot([completed.p.root, completed.p.ledger.path])
    result = invoke(completed)
    assert result['state'] == 'reconciled_completed', result['reason_code']
    assert result['can_dispatch'] is False
    assert snapshot([completed.p.root, completed.p.ledger.path]) == before


@pytest.mark.parametrize('change', ['middle-response', 'middle-target', 'middle-prompt',
                                   'extra-send', 'earlier-terminal', 'too-many-waits'])
def test_intermediate_wait_evidence_cannot_hide_unknown_or_new_dispatch(completed, change):
    r, p = completed, completed.p
    multiple_waits(r, 6 if change == 'too-many-waits' else 2)
    if change == 'middle-response':
        update(p.root / 'mcp/rpc-0006-response.json', lambda value: value.update(id=99))
    elif change in {'middle-target', 'extra-send'}:
        update(p.root / 'mcp/rpc-0006-intent.json', lambda value: value['params'].update(
            name='send_bot_message' if change == 'extra-send' else 'wait_for_conversation',
            arguments={'target_type': 'bot', 'target_id': 'other', 'task_id': 'offline-task',
                       'scope': 'job', 'timeout_seconds': 30}))
    elif change in {'middle-prompt', 'earlier-terminal'}:
        path = p.root / 'observation-wait-00.json'
        if change == 'middle-prompt':
            update(path, lambda value: value['messages'][0].update(text='other'))
        else:
            update(path, lambda value: value.update(state='completed', status='settled'))
        save_rpc(r, 6, dispatch._read(path))
    assert invoke(r)['state'] == 'blocked'


@pytest.mark.parametrize('filename,value', [('targets.json', []), ('dispatch-intent.json', None),
                                          ('returned.json', {'candidate': []})])
def test_malformed_structures_return_blocked_without_crashing(completed, filename, value):
    put(completed.p.root / filename, value)
    result = invoke(completed)
    assert result['state'] == 'blocked' and result['can_dispatch'] is False
