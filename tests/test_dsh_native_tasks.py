"""Offline receipt fixtures, an actual isolated SQLite ledger, no API or UI."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import threading

import pytest

from agent_service import budget, dsh_native_resume as resume, dsh_native_tasks as tasks
from agent_service.dsh_native_gateway import encoded, PREFLIGHT_FAILURE
from agent_service.dsh_native_input import project_request


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def inventory(root):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}


@pytest.fixture
def native(tmp_path, monkeypatch):
    ledger_path = tmp_path / 'ledger.sqlite3'
    ledger = budget.BudgetLedger(ledger_path)
    monkeypatch.setattr(budget, 'DEFAULT_LEDGER', ledger_path)
    monkeypatch.setattr(tasks, 'DEFAULT_LEDGER', ledger_path)
    monkeypatch.setattr(resume, 'CloudClient', tasks._ledger_client)
    monkeypatch.setattr(resume, 'CLAIMS', tmp_path / 'claims')

    def call(root, content='request', *, failed=False, messages=None, started_at=None):
        request = {'messages': messages if messages is not None else [{'role': 'user', 'content': content}], 'tools': []}
        fingerprint = sha256(encoded(request)).hexdigest()
        folder = root / 'gateway' / ('call-' + fingerprint)
        put(folder / 'request.json', request)
        wire, projection = project_request(request)
        put(folder / 'wire-request.json', wire)
        put(folder / 'projection.json', projection)
        put(folder / 'intent.json', {'request_sha256': fingerprint,
            **({'started_at': started_at} if started_at is not None else {}),
            'request_file_sha256': sha256((folder / 'request.json').read_bytes()).hexdigest(),
            'wire_file_sha256': sha256((folder / 'wire-request.json').read_bytes()).hexdigest(),
            'projection_file_sha256': sha256((folder / 'projection.json').read_bytes()).hexdigest(),
            'automatic_retry': 'proven_preflight_only', 'max_preflight_attempts': 3})
        if failed:
            for number in range(1, 4):
                attempt = folder / f'attempt-{number:02d}'
                put(attempt / 'intent.json', {'request_sha256': fingerprint, 'attempt': number})
                put(attempt / 'failed.json', {'ledger': None, 'preflight_proof': PREFLIGHT_FAILURE,
                                             'automatic_retry': number < 3})
            put(folder / 'failed.json', {'code': 'model_network_failed', 'ledger': None,
                'preflight_proof': PREFLIGHT_FAILURE, 'automatic_retry': False})
        else:
            usage = {'prompt_tokens': 3, 'completion_tokens': 2, 'total_tokens': 5}
            reservation = ledger.reserve(100, fingerprint)
            ledger.settle(reservation, 50, usage)
            record = {'reservation_id': reservation, 'state': 'settled', 'provider': 'openai',
                      'model': 'gpt-6.1-terra', 'returned_model': 'gpt-6.1-terra',
                      'usage': usage, 'charged_micro': 50}
            completion = {'choices': [{'message': {'role': 'assistant', 'content': 'done'}}]}
            put(folder / 'attempt-01/intent.json', {'request_sha256': fingerprint, 'attempt': 1})
            put(folder / 'attempt-01/completed.json', {'ledger': record,
                'completion_sha256': sha256(encoded(completion)).hexdigest()})
            put(folder / 'response.json', {'ledger': record, 'completion': completion,
                'sha256': sha256(encoded(completion)).hexdigest()})
        return folder

    def make(root=None, workspace=None, readonly=False):
        root = root or tmp_path / 'source'
        workspace = workspace or tmp_path / 'source-workspace'
        (workspace / 'outputs').mkdir(parents=True, exist_ok=True)
        put(root / 'profile-input.json', {'profile': 'headless', 'model': 'gpt-6.1-terra',
            'workspaceRoot': str(workspace), 'readOnlyContinuation': readonly})
        put(root / 'gateway/transport.json', {'schema': 2, 'production': True,
            'max_calls': 8, 'max_preflight_attempts': 3, 'shared_ledger': 'existing CloudClient default'})
        put(root / 'supervisor-result.json', {'exit_code': 0, 'timed_out': False, 'blocked': False,
            'model_calls': 1, 'elapsed_seconds': 1.5, 'owned_process_tree_closed': True})
        event = {'type': 'final', 'reason': {'kind': 'completed'}, 'sessionId': 'session-offline', 'text': 'done'}
        root.joinpath('stdout.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
        args = {'file_path': 'outputs/result.txt', 'content': '示例\nexact bytes'}
        if readonly:
            args.pop('content')
        else:
            (workspace / 'outputs/result.txt').write_bytes(args['content'].encode('utf-8'))
        put(root / 'tools/one.intent.json', {'name': 'read' if readonly else 'write',
            'session_id': 'session-offline', 'arguments': args})
        for suffix in ('result', 'final'):
            put(root / f'tools/one.{suffix}.json', {'unknown': False, 'result': {'isError': False, 'value': {}}})
        call(root)
        return root, workspace

    make.call = call
    return make


def test_actual_sqlite_and_exact_write_receipts_prove_handoff_without_mutation(native, tmp_path):
    source, _ = native()
    before = inventory(tmp_path)
    outputs = tasks.inspect_native_outputs(source)
    assert outputs[0]['size'] == len('示例\nexact bytes'.encode('utf-8'))
    assert tasks._inspect_run(source)['metrics']['charged_micro'] == 50
    assert inventory(tmp_path) == before


@pytest.mark.parametrize('change', ['missing_final', 'unknown', 'failed', 'unpaired', 'bytes', 'escape',
                                   'edit', 'repeat', 'missing_model', 'ledger', 'projection', 'final'])
def test_evidence_guards_reject_incomplete_or_changed_output(native, change):
    source, workspace = native()
    if change == 'missing_final':
        (source / 'tools/one.final.json').unlink()
    elif change in ('unknown', 'failed'):
        put(source / 'tools/one.final.json', {'unknown': change == 'unknown', 'result': {'isError': True}})
    elif change == 'unpaired':
        put(source / 'tools/extra.final.json', {})
    elif change == 'bytes':
        (workspace / 'outputs/result.txt').write_text('changed', encoding='utf-8')
    elif change in ('escape', 'edit', 'repeat'):
        path = source / 'tools/one.intent.json'
        intent = json.loads(path.read_text('utf-8'))
        if change == 'escape':
            intent['arguments']['file_path'] = '../elsewhere.txt'
        elif change == 'edit':
            intent['name'] = 'edit'
        else:
            for suffix in ('intent', 'result', 'final'):
                (source / f'tools/two.{suffix}.json').write_bytes((source / f'tools/one.{suffix}.json').read_bytes())
        put(path, intent)
    elif change == 'missing_model':
        next((source / 'gateway').glob('call-*/response.json')).unlink()
    elif change == 'ledger':
        import sqlite3
        with sqlite3.connect(tasks.DEFAULT_LEDGER) as db:
            db.execute('UPDATE reservations SET charge_micro = 49')
    elif change == 'projection':
        put(next((source / 'gateway').glob('call-*/projection.json')), {})
    else:
        put(source / 'stdout.jsonl', {'type': 'final', 'reason': {'kind': 'failed'}})
    with pytest.raises((ValueError, KeyError, OSError)):
        tasks.inspect_native_outputs(source)


def test_new_task_copies_verified_bytes_compact_prompt_and_originals_stay_immutable(native, tmp_path):
    source, workspace = native()
    before = inventory(source)
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('请从报告提出下一步', source_run=source)
    assert tasks.NativeTaskStore(store.base).inspect(record['id'])['status'] == 'prepared'
    copied = Path(record['inputs'][0]['copy']['path'])
    assert copied.read_bytes() == (workspace / 'outputs/result.txt').read_bytes()
    assert copied != workspace / 'outputs/result.txt'
    prompt = Path(record['task_file']).read_text('utf-8')
    assert 'inputs/01-result.txt' in prompt and 'session-offline' not in prompt and str(source) not in prompt
    assert inventory(source) == before
    copied.write_text('tampered', encoding='utf-8')
    with pytest.raises(ValueError, match='input_changed'):
        store.execute(record['id'])
    assert not (Path(record['task_file']).parent / 'execution-claim.json').exists()


def test_original_change_and_bad_receipts_block_new_submission(native, tmp_path):
    source, workspace = native()
    (workspace / 'outputs/result.txt').write_bytes(b'changed')
    with pytest.raises(ValueError, match='written_bytes_changed'):
        tasks.NativeTaskStore(tmp_path / 'tasks').prepare('next', source_run=source)
    assert not (tmp_path / 'tasks').exists()


def test_selected_input_is_copied_and_modified_original_is_rejected(tmp_path):
    original = tmp_path / 'my-input.txt'
    original.write_bytes(b'keep source')
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('summarize', input_paths=[original])
    assert original.read_bytes() == b'keep source'
    original.write_bytes(b'changed by user')
    assert store.inspect(record['id'])['error'] == 'native_task_input_changed'


def test_exclusive_claim_and_restart_never_launch_or_replay(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('draft')
    put(store.base / record['id'] / 'execution-claim.json', {'id': record['id']})
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *_a, **_kw: pytest.fail('must not launch'))
    assert tasks.NativeTaskStore(store.base).inspect(record['id'])['status'] == 'interrupted'
    assert store.list_tasks()[0]['status'] == 'interrupted'
    with pytest.raises(FileExistsError):
        store.execute(record['id'])


def test_stop_before_launch_is_terminal_unknown_and_single_use(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('draft')
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *_a, **_kw: pytest.fail('must not launch'))
    result = store.execute(record['id'], stop_event=stop)
    assert result['status'] == 'interrupted' and 'unknown' in result['error']
    assert tasks.NativeTaskStore(store.base).inspect(record['id'])['status'] == 'interrupted'
    with pytest.raises(FileExistsError):
        store.execute(record['id'])


def test_execute_real_launcher_command_owned_before_gate_and_no_replay(tmp_path, monkeypatch, native):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('new task')
    state = {'owned': False, 'closed': False, 'launches': 0}

    class Input:
        closed = False
        def write(self, token):
            assert state['owned'] and token == b'1'
        def close(self):
            self.closed = True

    class Process:
        stdin = Input()
        returncode = None
        def __init__(self, command, **options):
            state['launches'] += 1
            assert command[0] == tasks.sys.executable and command[3].endswith('run_jarvis_native_dsh.py')
            assert command[-4:] == ['--max-calls', '20', '--seconds', '240']
            assert 'shell' not in options and options['creationflags'] == subprocess.CREATE_NO_WINDOW
            native(Path(record['run_root']), Path(record['workspace']))
            transport = Path(record['run_root']) / 'gateway/transport.json'
            put(transport, dict(json.loads(transport.read_text('utf-8')), max_calls=20))
        def poll(self):
            return self.returncode
        def wait(self, timeout):
            self.returncode = 0
            return 0

    class Owner:
        def __init__(self, process):
            state['owned'] = True
        def close(self):
            state['closed'] = True

    monkeypatch.setattr(tasks.subprocess, 'Popen', Process)
    monkeypatch.setattr(tasks, 'WindowsJob', Owner)
    result = store.execute(record['id'])
    assert result['status'] == 'execution_completed' and result['semantic_goal_success'] is None
    assert len(result['artifacts']) == 1 and state['closed']
    assert tasks.NativeTaskStore(store.base).inspect(record['id'])['status'] == 'execution_completed'
    with pytest.raises(FileExistsError):
        store.execute(record['id'])
    assert state['launches'] == 1
    Path(result['artifacts'][0]['path']).write_bytes(b'changed after completion')
    assert store.inspect(record['id'])['status'] == 'validation_failed'


def test_stop_after_launch_closes_owned_tree_and_does_not_replay(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('new task')
    stop = threading.Event()
    state = {'owned': False, 'closed': False, 'killed': False, 'gated': False}

    class Input:
        closed = False
        def write(self, token):
            assert state['owned']
            state['gated'] = True
            stop.set()
        def close(self):
            self.closed = True

    class Process:
        stdin = Input()
        returncode = None
        def __init__(self, *_args, **_kw):
            pass
        def poll(self):
            return self.returncode
        def kill(self):
            state['killed'] = True
            self.returncode = -1
        def wait(self, timeout):
            return self.returncode

    class Owner:
        def __init__(self, _process):
            state['owned'] = True
        def close(self):
            state['closed'] = True

    monkeypatch.setattr(tasks.subprocess, 'Popen', Process)
    monkeypatch.setattr(tasks, 'WindowsJob', Owner)
    result = store.execute(record['id'], stop_event=stop)
    assert result['status'] == 'interrupted' and result['metrics']['totals_complete'] is False
    assert state == {'owned': True, 'closed': True, 'killed': True, 'gated': True}
    with pytest.raises(FileExistsError):
        store.execute(record['id'])


@pytest.mark.parametrize('short', [False, True])
def test_automatic_readonly_child_proves_parent_artifacts_without_reclassifying_failure(native, tmp_path, short):
    parent, workspace = native()
    failed = native.call(parent, 'failed request', failed=True)
    put(parent / 'gateway/blocked.json', {'reason': 'model_call_failed_no_replay', 'automatic_replay': False})
    put(parent / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False, 'blocked': True,
        'model_calls': 2, 'elapsed_seconds': 2.5, 'owned_process_tree_closed': True})
    parent.joinpath('stdout.jsonl').write_text(json.dumps({'type': 'session', 'sessionId': 'session-offline'}) + '\n', encoding='utf-8')
    log = parent / 'home/sessions/workspace/session-offline/session.v4.jsonl.zstd'
    log.parent.mkdir(parents=True)
    log.write_bytes(b'offline opaque native-session fixture, not a live runner claim')
    proof = resume.inspect_resume_source(parent)
    child = parent.with_name('r' if short else 'source-readonly')
    resume.materialize_resume(proof, child)
    native(child, workspace, readonly=True)
    for folder in (child / 'gateway').glob('call-*'):
        for entry in folder.rglob('*'):
            if entry.is_file():
                entry.unlink()
        for entry in sorted(folder.rglob('*'), reverse=True):
            if entry.is_dir():
                entry.rmdir()
        folder.rmdir()
    # A new child request must retain all parent non-system history plus a
    # new continuation user instruction, not just a claimed config hash.
    child_request = proof['history'][0]['content']
    child_call = native.call(child, child_request)
    old_request = json.loads((child_call / 'request.json').read_text('utf-8'))
    old_request['messages'].append({'role': 'user', 'content': 'readonly continuation'})
    fingerprint = sha256(encoded(old_request)).hexdigest()
    replacement = child_call.with_name('call-' + fingerprint)
    child_call.rename(replacement)
    put(replacement / 'request.json', old_request)
    wire, projection = project_request(old_request)
    put(replacement / 'wire-request.json', wire)
    put(replacement / 'projection.json', projection)
    intent = json.loads((replacement / 'intent.json').read_text('utf-8'))
    intent.update(request_sha256=fingerprint,
        request_file_sha256=sha256((replacement / 'request.json').read_bytes()).hexdigest(),
        wire_file_sha256=sha256((replacement / 'wire-request.json').read_bytes()).hexdigest(),
        projection_file_sha256=sha256((replacement / 'projection.json').read_bytes()).hexdigest())
    put(replacement / 'intent.json', intent)
    put(replacement / 'attempt-01/intent.json', {'request_sha256': fingerprint, 'attempt': 1})
    put(child / 'launch.json', {'continuation_source': str(parent)})
    config = json.loads((child / 'gateway/transport.json').read_text('utf-8'))
    config['expected_history_sha256'] = sha256(encoded(proof['history'])).hexdigest()
    put(child / 'gateway/transport.json', config)
    # Child charges are counted even if a stop prevents the launcher's final
    # automatic-continuation link from being written.
    failure_metrics = tasks._failure_metrics(parent)
    assert failure_metrics['paid_calls'] == 2 and failure_metrics['charged_micro'] == 100
    assert failure_metrics['totals_complete'] is False
    put(parent / 'automatic-continuation.json', {'parent_exit_code': 1, 'child': str(child),
        'child_exit_code': 0, 'scope': 'read_only', 'parent_changed_to_success': False})
    before = inventory(tmp_path)
    result = tasks._inspect_run(child)
    assert result['parent_failure_preserved'] and result['metrics']['model_calls'] == 3
    assert result['metrics']['paid_calls'] == 2 and result['metrics']['total_tokens'] == 10
    assert tasks.inspect_native_outputs(parent) == result['artifacts']
    assert inventory(tmp_path) == before
    assert json.loads((parent / 'supervisor-result.json').read_text())['exit_code'] == 1
    put(child / 'continuation.json', dict(proof, history=[]))
    with pytest.raises(ValueError, match='continuation_proof_changed'):
        tasks.inspect_native_outputs(child)


def test_list_is_lightweight_and_errors_do_not_expose_exception_text(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('draft')
    monkeypatch.setattr(tasks, '_inspect_run', lambda _path: pytest.fail('history must be lightweight'))
    assert store.list_tasks()[0]['id'] == record['id']
    assert tasks._safe_error(RuntimeError('secret-token-example')) == 'native_task_evidence_invalid'
    assert tasks._safe_error(ValueError('native_task_edit_artifact_proof_unsupported')).endswith('_unsupported')


def test_link_input_and_traversal_task_ids_refused(tmp_path):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    with pytest.raises(ValueError, match='id_invalid'):
        store.inspect('../outside')
    source = tmp_path / 'source.txt'
    source.write_bytes(b'original')
    link = tmp_path / 'link.txt'
    try:
        link.symlink_to(source)
    except OSError:
        pytest.skip('symlink permission unavailable')
    with pytest.raises(ValueError, match='link_rejected'):
        store.prepare('read', input_paths=[link])


@pytest.mark.parametrize('damage', [None, 'missing', 'session', 'call', 'result', 'disabled', 'web_fetch'])
def test_browser_handoff_requires_exact_native_preflight_pair(native, damage):
    root, _ = native()
    config = json.loads((root / 'profile-input.json').read_text('utf-8'))
    config.update(browser={'enabled': damage != 'disabled', 'headless': True}, allowedBrowserHosts=['example.org'])
    put(root / 'profile-input.json', config)
    intent = {'name': 'mcp__playwright-mcp__browser_navigate', 'session_id': 'session-offline',
        'call_id': 'preflight', 'arguments': {'url': 'about:blank'}}
    if damage == 'web_fetch':
        intent['name'] = 'web_fetch'
    value = {'isError': False, 'value': {'content': 'offline page'}}
    put(root / 'tools/pre.intent.json', intent)
    for suffix in ('result', 'final'):
        put(root / f'tools/pre.{suffix}.json', {'unknown': False, 'result': value})
    preflight = {'passed': True, 'session_id': 'session-offline', 'call_id': 'preflight',
        'url': 'about:blank', 'result': value}
    if damage == 'session':
        preflight['session_id'] = 'different'
    elif damage == 'call':
        preflight['call_id'] = 'different'
    elif damage == 'result':
        preflight['result'] = {'isError': False, 'value': {'content': 'different'}}
    if damage != 'missing':
        put(root / 'tools/one.browser-preflight.json', preflight)
    if damage is None:
        assert len(tasks.inspect_native_outputs(root)) == 1
    else:
        with pytest.raises(ValueError, match='browser_'):
            tasks.inspect_native_outputs(root)


@pytest.mark.parametrize('damage', [None, 'seal', 'outer', 'missing_outer'])
def test_source_handoff_independently_validates_actual_desktop_session(native, monkeypatch, damage):
    from agent_service.dsh_direct import DirectDesktopSession, DIRECT_TOOL_SPECS
    from agent_service import windows_visual_memory
    from test_dsh_desktop import Backend, WINDOW, INSTRUCTION, scope, step
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])
    root, _ = native()
    config = json.loads((root / 'profile-input.json').read_text('utf-8'))
    config['windowsTools'] = DIRECT_TOOL_SPECS
    put(root / 'profile-input.json', config)
    put(root / 'launch.json', {'task': INSTRUCTION})
    backend = Backend()
    job = DirectDesktopSession(root / 'windows', INSTRUCTION, [WINDOW], backend, scope=scope())
    requests = [({'request_id': 'o', 'call_id': 'o', 'name': 'desktop_observe', 'arguments': {}}, 'observe')]
    packet = job.tool_handler(requests[0][0])
    requests.append(({'request_id': 's', 'call_id': 's', 'name': 'desktop_step', 'arguments': step(packet)}, 'step'))
    result = job.tool_handler(requests[1][0])
    for (request, stem), reply in zip(requests, (packet, result)):
        intent = {'name': request['name'], 'call_id': request['call_id'],
            'session_id': 'session-offline', 'arguments': request['arguments']}
        put(root / f'tools/{stem}.intent.json', intent)
        for suffix in ('result', 'final'):
            put(root / f'tools/{stem}.{suffix}.json', {'unknown': False,
                'result': {'isError': False, 'value': reply}})
    before = backend.observations, backend.actions[:]
    if damage == 'seal':
        seal = json.loads((root / 'windows/sealed-01.json').read_text('utf-8'))
        seal['summary_sha256'] = '0' * 64
        put(root / 'windows/sealed-01.json', seal)
    elif damage == 'outer':
        for suffix in ('result', 'final'):
            put(root / f'tools/step.{suffix}.json', {'unknown': False,
                'result': {'isError': False, 'value': {**result, 'execution_number': 99}}})
    elif damage == 'missing_outer':
        for suffix in ('intent', 'result', 'final'):
            (root / f'tools/step.{suffix}.json').unlink()
    if damage is None:
        assert len(tasks.inspect_native_outputs(root)) == 1
    else:
        with pytest.raises(ValueError, match='evidence_changed|windows_receipts_'):
            tasks.inspect_native_outputs(root)
    assert (backend.observations, backend.actions) == before


def partial_source(native, tmp_path, approved=None):
    """Failed owned task with the real pure profile generator and settled ledger."""
    from test_dsh_native_scope import profile
    original = tmp_path / 'original.txt'
    original.write_bytes(b'preserve source')
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    saved = store.prepare('file task', input_paths=[original], scope=approved)
    root, workspace = native(Path(saved['run_root']), Path(saved['workspace']))
    profile(root, workspace, approved or {'browser_hosts': [], 'windows': [], 'edge': None},
            Path(saved['task_file']).read_text('utf-8'))
    put(root / 'gateway/transport.json', dict(json.loads((root / 'gateway/transport.json').read_text('utf-8')), max_calls=saved['max_calls']))
    put(root / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False, 'blocked': False,
        'owned_process_tree_closed': True, 'model_calls': 1, 'elapsed_seconds': 1.5, 'run_root': str(root)})
    events = [{'type': 'session', 'sessionId': 'session-offline'},
              {'type': 'final', 'sessionId': 'session-offline', 'reason': {'kind': 'error'}}]
    (root / 'stdout.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n', encoding='utf-8')
    put(root.parent / 'execution-claim.json', {'id': saved['id'], 'automatic_replay': False,
        'submission_sha256': sha256(encoded(saved)).hexdigest()})
    put(root.parent / 'terminal.json', {'status': 'failed', 'artifacts': [], 'error': 'native_task_execution_failed'})
    return store, saved, root


def preflight_partial_source(native, tmp_path, monkeypatch, *, browser=False):
    from agent_service import dsh_native_scope as scope
    approved = None
    if browser:
        edge = tmp_path / 'msedge.exe'
        edge.write_bytes(b'offline executable identity fixture')
        monkeypatch.setattr(scope, '_edge', lambda: scope._file(edge))
        approved = scope.prepare_scope('file task', 'example.org')
    store, saved, root = partial_source(native, tmp_path, approved)
    native.call(root, 'last request before readback', failed=True)
    put(root / 'gateway/blocked.json', {'reason': 'model_call_failed_no_replay', 'automatic_replay': False})
    supervisor = json.loads((root / 'supervisor-result.json').read_text('utf-8'))
    put(root / 'supervisor-result.json', dict(supervisor, blocked=True, model_calls=2))
    if browser:
        value = {'isError': False, 'value': {}}
        put(root / 'tools/start.intent.json', {'name': 'mcp__playwright-mcp__browser_navigate',
            'session_id': 'session-offline', 'call_id': 'browser-start', 'arguments': {'url': 'about:blank'}})
        for suffix in ('result', 'final'):
            put(root / f'tools/start.{suffix}.json', {'unknown': False, 'result': value})
        put(root / 'tools/start.browser-preflight.json', {'passed': True, 'session_id': 'session-offline',
            'call_id': 'browser-start', 'url': 'about:blank', 'result': value})
        put(root / 'tools/page.intent.json', {'name': 'web_fetch', 'session_id': 'session-offline',
            'arguments': {'url': 'https://example.org/download.html'}})
        for suffix in ('result', 'final'):
            put(root / f'tools/page.{suffix}.json', {'unknown': False, 'result': value})
    return store, saved, root


@pytest.mark.parametrize('browser', [False, True])
def test_proven_unpaid_preflight_exports_completed_files_without_replaying(native, tmp_path, monkeypatch, browser):
    store, saved, root = preflight_partial_source(native, tmp_path, monkeypatch, browser=browser)
    before = inventory(root.parent)
    artifacts = tasks.inspect_partial_outputs(root)
    inspected = store.inspect(saved['id'])
    assert inspected['status'] == 'failed' and inspected['artifacts'] == []
    assert inspected['partial_verified'] and inspected['partial_artifacts'] == artifacts, inspected.get('partial_error')
    child = store.prepare('only read existing result', source_run=root, source_kind='verified_partial')
    assert not child.get('capability_scope') and not child.get('office_scope')
    assert child['source_artifacts'] == artifacts
    assert inventory(root.parent) == before
    Path(artifacts[0]['path']).write_bytes(b'changed output')
    assert store.inspect(child['id'])['status'] == 'validation_failed'


@pytest.mark.parametrize('damage', ['paid', 'missing_phase', 'second_failed_call', 'attempt',
    'blocked_reason', 'unknown_tool', 'click', 'windows', 'actor', 'input', 'budget', 'receipt'])
def test_preflight_browser_partial_stays_closed_to_unknown_and_actions(native, tmp_path, monkeypatch, damage):
    store, saved, root = preflight_partial_source(native, tmp_path, monkeypatch, browser=True)
    failed = next(p for p in (root / 'gateway').glob('call-*') if (p / 'failed.json').exists())
    if damage in {'paid', 'missing_phase'}:
        failure = json.loads((failed / 'failed.json').read_text('utf-8'))
        failure['ledger' if damage == 'paid' else 'preflight_proof'] = {'state': 'pending'} if damage == 'paid' else None
        put(failed / 'failed.json', failure)
    elif damage == 'second_failed_call': native.call(root, 'other failed request', failed=True)
    elif damage == 'attempt': put(failed / 'attempt-03/failed.json', {'ledger': None, 'preflight_proof': None})
    elif damage == 'blocked_reason': put(root / 'gateway/blocked.json', {'reason': 'unknown', 'automatic_replay': False})
    elif damage in {'unknown_tool', 'receipt'}:
        put(root / 'tools/page.final.json', {'unknown': damage == 'unknown_tool', 'result': {'isError': True}})
    elif damage == 'click':
        intent = json.loads((root / 'tools/page.intent.json').read_text('utf-8'))
        put(root / 'tools/page.intent.json', dict(intent, name='mcp__playwright-mcp__browser_click'))
    elif damage in {'windows', 'actor', 'input'}:
        config = json.loads((root / 'profile-input.json').read_text('utf-8'))
        config[{'windows': 'windowsTools', 'actor': 'agentDesktop', 'input': 'browserInteraction'}[damage]] = {'forged': True}
        put(root / 'profile-input.json', config)
    elif damage == 'budget':
        config = json.loads((root / 'gateway/transport.json').read_text('utf-8'))
        put(root / 'gateway/transport.json', dict(config, max_calls=saved['max_calls']+1))
    with pytest.raises((ValueError, KeyError, TypeError)):
        tasks.inspect_partial_outputs(root)
    assert not store.inspect(saved['id']).get('partial_verified')


@pytest.mark.parametrize('damage', ['none', 'file', 'wrong_claim', 'missing_claim'])
def test_only_exact_claimed_empty_failed_clone_allows_data_handoff(native, tmp_path, monkeypatch, damage):
    store, saved, root = preflight_partial_source(native, tmp_path, monkeypatch, browser=True)
    proof = tasks.inspect_recovery_source(root/'gateway')
    clone = root.with_name(root.name+'-readonly')
    (clone/'home/sessions/empty').mkdir(parents=True)
    key = sha256(encoded({'session_id':'session-offline', 'request_sha256':proof['request_sha256'],
                          'workspace':saved['workspace']})).hexdigest()
    if damage != 'missing_claim':
        put(resume.CLAIMS/(key+'.json'), {'source':str(root),'destination':str(clone),
            'request_sha256':'wrong' if damage=='wrong_claim' else proof['request_sha256'], 'automatic_replay':False})
    if damage == 'file': (clone/'launch.json').write_text('{}','utf-8')
    before = inventory(root.parent)
    inspected = store.inspect(saved['id'])
    assert inspected['status']=='failed'
    assert bool(inspected.get('partial_verified')) == (damage=='none')
    assert inventory(root.parent)==before


def test_empty_clone_cannot_start_during_readonly_data_handoff(native, tmp_path, monkeypatch):
    from agent_service.dsh_native_verification import verification_transaction
    store,saved,root=preflight_partial_source(native,tmp_path,monkeypatch,browser=True)
    clone=root.with_name(root.name+'-readonly');clone.mkdir()
    proof=tasks.inspect_recovery_source(root/'gateway')
    key=sha256(encoded({'session_id':'session-offline','request_sha256':proof['request_sha256'],
                       'workspace':saved['workspace']})).hexdigest()
    put(resume.CLAIMS/(key+'.json'), {'source':str(root),'destination':str(clone),
        'request_sha256':proof['request_sha256'],'automatic_replay':False})
    with pytest.raises(ValueError,match='verification_changed'):
        with verification_transaction(max_nodes=8192):
            assert tasks.inspect_partial_outputs(root)
            (clone/'launch.json').write_text('{}','utf-8')


@pytest.mark.parametrize('name', ['launch.json', 'patch.json'])
def test_partial_permission_inputs_change_before_readonly_exit_is_rejected(native,tmp_path,monkeypatch,name):
    from agent_service.dsh_native_verification import verification_transaction
    store,saved,root=preflight_partial_source(native,tmp_path,monkeypatch,browser=True)
    with pytest.raises(ValueError,match='verification_changed'):
        with verification_transaction(max_nodes=8192):
            assert tasks.inspect_partial_outputs(root)
            target=root/name
            target.write_bytes(target.read_bytes()+b' ')


def test_browser_partial_ignores_unrelated_sdk_cache_link_but_rechecks_owned_files(native,tmp_path,monkeypatch):
    import os
    store,saved,root=preflight_partial_source(native,tmp_path,monkeypatch,browser=True)
    cache=tmp_path/'external-sdk-cache';cache.mkdir()
    link=root/'home/cache-link'
    link.parent.mkdir(parents=True,exist_ok=True)
    try:os.symlink(cache,link,target_is_directory=True)
    except OSError as exc:pytest.skip('Symlink privilege unavailable: '+str(exc))
    inspected=store.inspect(saved['id']);assert inspected.get('partial_verified')
    child=store.prepare('read only',source_run=root,source_kind='verified_partial')
    assert child['source_artifacts']==inspected['partial_artifacts']
    Path(inspected['partial_artifacts'][0]['path']).write_bytes(b'changed')
    assert store.inspect(child['id'])['status']=='validation_failed'


@pytest.mark.parametrize('added',['tools/new.intent.json','gateway/extra.json','automatic-continuation.json'])
def test_file_only_partial_proof_closes_membership_without_guarding_sdk_home(native,tmp_path,added):
    from agent_service.dsh_native_verification import verification_transaction
    store,saved,root=partial_source(native,tmp_path)
    with pytest.raises(ValueError,match='verification_changed'):
        with verification_transaction(max_nodes=8192):
            assert tasks._source_outputs(root,'verified_partial')
            put(root/added,{'unexpected':True})


def test_partial_verified_handoff_preserves_failure_and_rechecks_parent(native, tmp_path):
    store, saved, root = partial_source(native, tmp_path)
    before = inventory(root.parent)
    outputs = tasks.inspect_partial_outputs(root)
    inspected = store.inspect(saved['id'])
    assert inspected['status'] == 'failed' and inspected['artifacts'] == []
    assert inspected['partial_verified'] and inspected['partial_artifacts'] == outputs
    with pytest.raises(ValueError, match='execution_not_completed'):
        tasks.inspect_native_outputs(root)
    child = store.prepare('只读取已有文件作新说明', source_run=root, source_kind='verified_partial')
    assert child['source_kind'] == 'verified_partial'
    assert child['source_artifacts'] == outputs
    assert child['workspace'] != saved['workspace']
    assert Path(child['inputs'][0]['copy']['path']).read_bytes() == Path(outputs[0]['path']).read_bytes()
    assert store.inspect(child['id'])['status'] == 'prepared'
    assert inventory(root.parent) == before
    Path(outputs[0]['path']).write_bytes(b'changed partial output')
    assert store.inspect(child['id'])['status'] == 'validation_failed'


@pytest.mark.parametrize('damage', ['interrupted', 'unknown', 'validation_failed', 'claim', 'closed', 'timeout',
    'blocked', 'continuation', 'missing_receipt', 'unknown_tool', 'pending', 'unsettled', 'input_changed',
    'profile', 'session', 'completed_final', 'unsupported_tool'])
def test_partial_sources_require_complete_file_only_failed_proof(native, tmp_path, damage):
    store, saved, root = partial_source(native, tmp_path)
    if damage in {'interrupted', 'unknown', 'validation_failed'}:
        put(root.parent / 'terminal.json', {'status': damage, 'artifacts': []})
    elif damage == 'claim':
        put(root.parent / 'execution-claim.json', {'id': saved['id'], 'automatic_replay': False})
    elif damage in {'closed', 'timeout', 'blocked'}:
        proof = json.loads((root / 'supervisor-result.json').read_text('utf-8'))
        proof[{'closed': 'owned_process_tree_closed', 'timeout': 'timed_out', 'blocked': 'blocked'}[damage]] = damage != 'closed'
        put(root / 'supervisor-result.json', proof)
    elif damage == 'continuation':
        root.with_name(root.name + '-readonly').mkdir()
    elif damage == 'missing_receipt':
        (root / 'tools/one.final.json').unlink()
    elif damage == 'unknown_tool':
        proof = json.loads((root / 'tools/one.final.json').read_text('utf-8'))
        put(root / 'tools/one.final.json', dict(proof, unknown=True))
    elif damage == 'pending':
        next((root / 'gateway').glob('call-*/response.json')).unlink()
    elif damage == 'unsettled':
        import sqlite3
        with sqlite3.connect(tasks.DEFAULT_LEDGER) as db:
            db.execute("UPDATE reservations SET charge_micro = NULL, settled_at = NULL, settled_day = NULL, usage_json = NULL")
    elif damage == 'input_changed':
        Path(saved['inputs'][0]['source']['path']).write_bytes(b'changed input')
    elif damage == 'profile':
        put(root / 'patch.json', {})
    elif damage in {'session', 'completed_final'}:
        events = [{'type': 'session', 'sessionId': 'session-offline'},
                  {'type': 'final', 'sessionId': 'other' if damage == 'session' else 'session-offline',
                   'reason': {'kind': 'completed' if damage == 'completed_final' else 'error'}}]
        (root / 'stdout.jsonl').write_text('\n'.join(json.dumps(e) for e in events), encoding='utf-8')
    else:
        put(root / 'tools/extra.intent.json', {'name': 'bash', 'session_id': 'session-offline', 'arguments': {}})
        for suffix in ('result', 'final'):
            put(root / f'tools/extra.{suffix}.json', {'unknown': False, 'result': {'isError': False, 'value': {}}})
    before = inventory(root.parent)
    with pytest.raises((ValueError, KeyError, OSError)):
        tasks.inspect_partial_outputs(root)
    inspected = store.inspect(saved['id'])
    assert not inspected.get('partial_verified')
    assert inventory(root.parent) == before


def test_native_default_budget20_and_legacy_file_budget8_are_separately_bound(tmp_path):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    new = store.prepare('new file task')
    assert (new['budget_version'], new['max_calls'], new['seconds']) == (1, 20, 240)
    put(store.base / new['id'] / 'submission.json', dict(new, max_calls=13))
    assert store.inspect(new['id'])['error'] == 'native_task_budget_binding_changed'
    legacy = dict(new)
    for name in ('budget_version', 'max_calls', 'seconds', 'source_kind'):
        legacy.pop(name)
    put(store.base / legacy['id'] / 'submission.json', legacy)
    loaded = store._submission(legacy['id'])
    assert loaded.get('max_calls', 8) == 8 and loaded.get('seconds', 240) == 240
    assert store.inspect(legacy['id'])['status'] == 'prepared'


def test_partial_native_internal_todo_is_proven_but_never_exported(native, tmp_path):
    store, saved, root = partial_source(native, tmp_path)
    expected = tasks.inspect_partial_outputs(root)
    put(root / 'tools/todo.intent.json', {'name': 'todo_write', 'session_id': 'session-offline',
        'arguments': {'todos': [{'content': '核对文件', 'status': 'completed'}]}})
    for suffix in ('result', 'final'):
        put(root / f'tools/todo.{suffix}.json', {'unknown': False, 'result': {'isError': False, 'value': {}}})
    assert tasks.inspect_partial_outputs(root) == expected
    assert store.inspect(saved['id'])['status'] == 'failed'
    put(root / 'tools/todo.final.json', {'unknown': True, 'result': {'isError': False, 'value': {}}})
    with pytest.raises(ValueError, match='tool_not_successful'):
        tasks.inspect_partial_outputs(root)
