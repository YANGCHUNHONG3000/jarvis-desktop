"""Offline boundary and immutable-prefix tests; no UI or model clients."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_agent_pause as pause
from agent_service import dsh_native_agent_desktop as actor
from agent_service import dsh_native_tasks as tasks
from agent_service.dsh_native_gateway import NativeGateway, encoded
from agent_service.openai_profile import MODEL


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def request():
    return {'model': MODEL, 'messages': [{'role': 'user', 'content': '继续核对剩余目标'}], 'tools': []}


def test_resume_prompt_v1_exact_and_v2_reuses_completed_capture_and_report(tmp_path):
    workspace, writable = tmp_path / 'workspace', tmp_path / 'workspace/outputs/continuation-child'
    legacy = ('继续同一原任务的未完成部分；此前已完成作用不得重放，先用新快照只读核对当前窗口。'
              '\n原任务：原任务\n本次新成果只能保存到 outputs/continuation-child/，不能覆盖任何旧文件。'
              '原会话中已有输入/进度仍可读取。完成后read读回新成果并说明实际结果。')
    assert pause.resume_prompt('原任务', workspace, writable) == legacy
    assert pause.resume_prompt('原任务', workspace, writable, version=1) == legacy
    current = pause.resume_prompt('原任务', workspace, writable, version=2)
    assert '复用原会话中已核验的窗口捕获、动作回执和已写成果' in current
    assert '仅当剩余桌面步骤确实需要新引用或当前证据时' in current
    assert '仅剩文件收尾时不再观察桌面' in current
    assert '已经写出的报告只用read读回核验，不重写、不覆盖' in current
    assert 'outputs/continuation-child/' in current
    assert '先用新快照只读核对当前窗口' not in current


@pytest.mark.parametrize('version', [True, False, 0, 3, '2', None, 2.0])
def test_resume_prompt_version_strictly_rejects_non_integer_or_unknown(tmp_path, version):
    with pytest.raises(ValueError, match='prompt_version_invalid'):
        pause.resume_prompt('任务', tmp_path, tmp_path / 'outputs/new', version=version)


@pytest.fixture
def resume_records(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    source_folder = store._folder('a' * 32)
    source_folder.mkdir(parents=True)
    workspace = source_folder / 'workspace'
    (workspace / 'outputs').mkdir(parents=True)
    scope = {'task': '读取已写报告核验，原捕获每窗口只用一次'}
    proof = {'source': str(source_folder / 'run'), 'workspace': str(workspace), 'scope': scope,
             'request_sha256': 'f' * 64, 'artifacts': [], 'max_calls': 14, 'seconds': 483}
    parent = {'schema': 1, 'id': source_folder.name, 'run_root': proof['source'],
              'task': scope['task'], 'workspace': str(workspace),
              'agent_desktop_scope': scope, 'budget_version': 4}
    save(source_folder / 'submission.json', parent)
    save(source_folder / 'terminal.json', {'status': 'paused'})
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'resume-claims')
    monkeypatch.setattr(pause, 'verify_pause_proof', lambda supplied: supplied)
    monkeypatch.setattr(pause, 'inspect_pause_source', lambda source: deepcopy(proof))
    monkeypatch.setattr(actor, 'validate_scope', lambda supplied, task, live=False: supplied)
    monkeypatch.setattr(actor, 'frozen_scope', lambda scope, prompt: {
        'scope': deepcopy(scope), 'prompt_sha256': sha256(prompt.encode()).hexdigest()})
    monkeypatch.setattr(tasks, '_source_outputs', lambda *args: [])
    def make(version=1, explicit=False):
        child_id = 'b' * 32
        child = store._folder(child_id)
        writable = pause.register_resume(proof, child, prompt_version=version)
        child.mkdir()
        prompt = pause.resume_prompt(parent['task'], workspace, writable, version=version)
        (child / 'task.txt').write_text(prompt, encoding='utf-8', newline='\n')
        save(child / 'agent-desktop-scope.json', actor.frozen_scope(scope, prompt))
        record = {**parent, 'id': child_id, 'run_root': str(child / 'run'),
            'task_file': str(child / 'task.txt'), 'task_file_sha256': sha256(prompt.encode()).hexdigest(),
            'workspace': str(workspace), 'agent_desktop_resume': deepcopy(proof),
            'agent_desktop_writable_root': str(writable), 'source_run': proof['source'],
            'source_kind': 'agent_desktop_pause', 'source_artifacts': [], 'inputs': [],
            'max_calls': proof['max_calls'], 'seconds': proof['seconds']}
        if version == 2 or explicit:
            record['agent_desktop_resume_prompt_version'] = version
        save(child / 'submission.json', record)
        return child, record
    return SimpleNamespace(store=store, proof=proof, parent=parent, make=make)


@pytest.mark.parametrize('version,explicit', [(1, False), (1, True), (2, True)])
def test_resume_submission_rebuilds_versioned_prompt_and_binds_claim(resume_records, version, explicit):
    child, record = resume_records.make(version, explicit)
    assert resume_records.store._submission(record['id']) == record
    claim = json.loads(pause._claim_path(resume_records.proof['source']).read_text(encoding='utf-8'))
    assert claim == pause._resume_claim(resume_records.proof, child, version)
    assert ('agent_desktop_resume_prompt_version' in claim) is (version == 2)


@pytest.mark.parametrize('tamper', ['version', 'claim', 'prompt', 'boolean'])
def test_v2_resume_version_cannot_be_downgraded_or_relabelled(resume_records, tamper):
    child, record = resume_records.make(2)
    if tamper == 'claim':
        claim = pause._resume_claim(resume_records.proof, child, 1)
        save(pause._claim_path(resume_records.proof['source']), claim)
    elif tamper == 'boolean':
        record['agent_desktop_resume_prompt_version'] = True
        save(child / 'submission.json', record)
    else:
        if tamper == 'version':
            # Even a self-consistent rewritten task/scope/hash cannot change
            # the registered v2 claim into a legacy-v1 continuation.
            record['agent_desktop_resume_prompt_version'] = 1
        prompt = pause.resume_prompt(record['task'], record['workspace'], record['agent_desktop_writable_root'])
        (child / 'task.txt').write_text(prompt, encoding='utf-8')
        record['task_file_sha256'] = sha256(prompt.encode()).hexdigest()
        save(child / 'agent-desktop-scope.json', actor.frozen_scope(record['agent_desktop_scope'], prompt))
        save(child / 'submission.json', record)
    with pytest.raises(ValueError, match='prompt_version_invalid|resume_binding_changed'):
        resume_records.store._submission(record['id'])


@pytest.mark.parametrize('policy', [None, 'native-readonly-json-shapes-v2'])
def test_prepare_new_resume_binds_v2_without_modifying_old_parent(resume_records, monkeypatch, policy):
    fixture = resume_records
    if policy is not None:
        fixture.parent['input_policy'] = policy
        save(Path(fixture.proof['source']).parent / 'submission.json', fixture.parent)
    original_submission = fixture.store._submission
    monkeypatch.setattr(fixture.store, '_submission', lambda task_id: deepcopy(fixture.parent)
        if task_id == fixture.parent['id'] else original_submission(task_id))
    source_folder = Path(fixture.proof['source']).parent
    before = pause._inventory(source_folder)
    record = fixture.store.prepare_agent_desktop_resume(fixture.parent['id'])
    assert record.get('input_policy') == policy
    assert record['agent_desktop_resume_prompt_version'] == 2
    assert record['max_calls'] == fixture.proof['max_calls'] and record['seconds'] == fixture.proof['seconds']
    assert pause._inventory(source_folder) == before
    assert '仅剩文件收尾时不再观察桌面' in Path(record['task_file']).read_text(encoding='utf-8')
    claim = json.loads(pause._claim_path(fixture.proof['source']).read_text(encoding='utf-8'))
    assert claim['agent_desktop_resume_prompt_version'] == 2
    assert original_submission(record['id']) == record


def test_execution_claim_hash_keeps_resume_version_bound_even_if_all_prompt_files_rewritten(resume_records):
    child, record = resume_records.make(2)
    save(child / 'execution-claim.json', {'submission_sha256': sha256(encoded(record)).hexdigest()})
    record['agent_desktop_resume_prompt_version'] = 1
    prompt = pause.resume_prompt(record['task'], record['workspace'], record['agent_desktop_writable_root'])
    record['task_file_sha256'] = sha256(prompt.encode()).hexdigest()
    (child / 'task.txt').write_text(prompt, encoding='utf-8')
    save(child / 'submission.json', record)
    save(child / 'agent-desktop-scope.json', actor.frozen_scope(record['agent_desktop_scope'], prompt))
    save(pause._claim_path(resume_records.proof['source']), pause._resume_claim(resume_records.proof, child, 1))
    with pytest.raises(ValueError, match='native_task_submission_changed'):
        resume_records.store._submission(record['id'])


@pytest.mark.parametrize('existing_native_home', [False, True])
def test_materialize_preserves_sdk_session_without_copying_native_refs(tmp_path, monkeypatch, existing_native_home):
    source = tmp_path / 'parent/run'
    destination = tmp_path / 'child/run'
    relative = 'home/sessions/project/session-id/session.v4.jsonl.zstd'
    original = source / relative
    original.parent.mkdir(parents=True)
    original.write_bytes(b'original-codec-bytes-not-reencoded')
    save(source / 'home/agent-desktop/snapshots/old-refmap.json', {'ref': 'old-private-cache'})
    before = pause._inventory(source)
    monkeypatch.setattr(pause, 'verify_pause_proof', lambda proof: None)
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'claims')
    proof = {'source': str(source), 'session_files': [relative]}
    save(pause._claim_path(source), {'child': str(destination.parent)})
    (destination / 'home').mkdir(parents=True)
    if existing_native_home:
        (destination / 'home/agent-desktop').mkdir()
        with pytest.raises(ValueError, match='home_not_fresh'):
            pause.materialize_pause(proof, destination)
        assert not (destination / relative).exists()
    else:
        pause.materialize_pause(proof, destination)
        assert (destination / relative).read_bytes() == original.read_bytes()
        assert not (destination / 'home/agent-desktop').exists()
        assert json.loads((destination / 'agent-desktop-continuation.json').read_text()) == proof
    assert pause._inventory(source) == before


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    run = tmp_path / 'run'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    clients = []
    def no_client():
        clients.append('client-created')
        pytest.fail('Pause crossed the client/fee boundary')
    gateway = NativeGateway(run / 'gateway', client_factory=no_client, agent_desktop=object())
    (run / 'tools').mkdir()
    save(run / 'profile-input.json', {'agentDesktop': {'schema': 1}, 'workspaceRoot': str(workspace)})
    monkeypatch.setattr(tasks, '_tools', lambda *args, **kwargs: ([], set()))
    monkeypatch.setattr(actor, 'inspect_agent_desktop', lambda *args, **kwargs: {'ok': True})
    return gateway, run, clients


def test_capture_without_marker_does_not_inspect_or_construct_client(boundary, monkeypatch):
    gateway, run, clients = boundary
    monkeypatch.setattr(tasks, '_tools', lambda *args, **kwargs: pytest.fail('No pause requested'))
    monkeypatch.setattr(actor, 'inspect_agent_desktop', lambda *args, **kwargs: pytest.fail('No pause requested'))
    assert pause.capture_pause(gateway, request()) is None
    assert clients == [] and gateway.calls == 0
    assert not (run / 'agent-desktop-pause.json').exists()
    assert not list(gateway.root.glob('call-*'))


def test_marker_captured_before_model_folder_client_or_fee(boundary):
    gateway, run, clients = boundary
    marker = {'schema': 1, 'task_id': 'offline', 'run_root': str(run)}
    save(run.parent / 'agent-desktop-pause-request.json', marker)
    with pytest.raises(ValueError, match='paused_before_model'):
        gateway.complete(request())
    assert clients == [] and gateway.calls == 0
    assert not list(gateway.root.glob('call-*'))
    saved = json.loads((run / 'agent-desktop-pause.json').read_text(encoding='utf-8'))
    assert saved['request'] == request() and saved['marker'] == marker
    assert saved['request_sha256'] == sha256(encoded(request())).hexdigest()
    assert saved['completed_calls'] == 0 and saved['automatic_replay'] is False


def test_existing_settlements_checked_without_new_model_call(boundary, monkeypatch):
    gateway, run, clients = boundary
    save(run.parent / 'agent-desktop-pause-request.json', {'schema': 1})
    existing = gateway.root / 'call-prior-settled'
    existing.mkdir()
    gateway.calls = 1
    checked = []
    monkeypatch.setattr(gateway, '_cached', lambda folder, fingerprint: checked.append((folder, fingerprint)))
    with pytest.raises(ValueError, match='paused_before_model'):
        pause.capture_pause(gateway, request())
    assert checked == [(existing, 'prior-settled')] and clients == [] and gateway.calls == 1
    assert list(gateway.root.glob('call-*')) == [existing]


@pytest.mark.parametrize('failure', ['tool_pending', 'actor_unknown', 'actor_errors', 'settlement_pending', 'blocked'])
def test_pending_unknown_or_unsettled_prefix_cannot_be_paused(boundary, monkeypatch, failure):
    gateway, run, clients = boundary
    save(run.parent / 'agent-desktop-pause-request.json', {'schema': 1})
    if failure == 'tool_pending':
        def incomplete(*args, **kwargs):
            raise ValueError('native_task_tool_receipts_unpaired')
        monkeypatch.setattr(tasks, '_tools', incomplete)
    elif failure == 'actor_unknown':
        monkeypatch.setattr(actor, 'inspect_agent_desktop', lambda *a, **k: {'ok': False})
    elif failure == 'actor_errors':
        monkeypatch.setattr(actor, 'inspect_agent_desktop', lambda *a, **k: {'ok': True, 'errors': ['unknown']})
    elif failure == 'settlement_pending':
        (gateway.root / 'call-pending').mkdir()
        def unsettled(*args):
            raise ValueError('native_gateway_unknown_no_replay')
        monkeypatch.setattr(gateway, '_cached', unsettled)
    else:
        gateway.block('offline-unresolved')
    with pytest.raises(ValueError):
        pause.capture_pause(gateway, request())
    assert clients == [] and not (run / 'agent-desktop-pause.json').exists()


def test_single_generation_accepts_original_and_one_child(tmp_path):
    original = tmp_path / 'original/run'
    child = tmp_path / 'child/run'
    save(original.parent / 'submission.json', {'agent_desktop_scope': {'task': 'original'}})
    assert pause._single_generation({}, original) is None
    assert pause._single_generation({'agent_desktop_resume': {'source': str(original)}}, child) is None


@pytest.mark.parametrize('kind', ['self', 'two_cycle', 'multiple_generations', 'not_run'])
def test_single_generation_rejects_cycles_and_recursive_ancestry(tmp_path, kind):
    first, second, third = (tmp_path / name / 'run' for name in ('a', 'b', 'c'))
    save(first.parent / 'submission.json', {})
    save(second.parent / 'submission.json', {'agent_desktop_resume': {'source': str(first)}})
    if kind == 'self':
        current, ancestor = first, first
    elif kind == 'two_cycle':
        save(first.parent / 'submission.json', {'agent_desktop_resume': {'source': str(second)}})
        current, ancestor = first, second
    elif kind == 'multiple_generations':
        current, ancestor = third, second
    else:
        current, ancestor = third, first.parent / 'not-run'
    with pytest.raises(ValueError, match='single_generation_only'):
        pause._single_generation({'agent_desktop_resume': {'source': str(ancestor)}}, current)


@pytest.fixture
def paused_source(tmp_path, monkeypatch):
    folder = tmp_path / 'tasks' / ('a' * 32)
    source, workspace = folder / 'run', folder / 'workspace'
    source.mkdir(parents=True)
    (source / 'tools').mkdir()
    (workspace / 'inputs').mkdir(parents=True)
    (workspace / 'outputs').mkdir()
    (workspace / 'inputs/original.txt').write_bytes(b'immutable input')
    (workspace / 'outputs/progress.md').write_bytes(b'original completed progress')
    scope = {'task': '原任务'}
    config = {'workspaceRoot': str(workspace), 'agentDesktop': {'schema': 1, 'offline': True}}
    record = {'schema': 1, 'id': folder.name, 'run_root': str(source), 'agent_desktop_scope': scope,
              'seconds': 600, 'task': scope['task']}
    marker = {'schema': 1, 'task_id': record['id'], 'run_root': str(source),
              'submission_sha256': sha256(encoded(record)).hexdigest()}
    save(folder / 'submission.json', record)
    save(source / 'profile-input.json', config)
    save(source.parent / 'agent-desktop-pause-request.json', marker)
    save(source / 'agent-desktop-pause.json', {'schema': 1, 'kind': 'settled_tools_before_model',
         'request': request(), 'request_sha256': sha256(encoded(request())).hexdigest(),
         'marker': marker, 'completed_calls': 0, 'scope_sha256': sha256(encoded(config['agentDesktop'])).hexdigest(),
         'tools_prefix': {}, 'automatic_replay': False})
    save(source / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False,
         'owned_process_tree_closed': True, 'model_calls': 0, 'elapsed_seconds': 2.0})
    save(source / 'gateway/transport.json', {'max_calls': 20})
    session = 'session-offline'
    (source / 'stdout.jsonl').write_text(json.dumps({'type': 'session', 'sessionId': session}) + '\n', encoding='utf-8')
    session_file = source / 'home/sessions' / session / 'session.v4.jsonl.zstd'
    session_file.parent.mkdir(parents=True)
    session_file.write_bytes(b'offline opaque session bytes; no SDK decode required')
    actor_proof = {'ok': True, 'completed_semantic_keys': ['already-completed-key']}
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(tasks.NativeTaskStore, '_submission', lambda self, task_id: deepcopy(record))
    monkeypatch.setattr(tasks, '_tools', lambda *args, **kwargs: ([], {session}))
    monkeypatch.setattr(actor, 'inspect_agent_desktop', lambda *args, **kwargs: deepcopy(actor_proof))
    return SimpleNamespace(source=source, workspace=workspace, record=record,
                           actor_proof=actor_proof, session_file=session_file)


def test_pause_source_inspection_preserves_real_inventory_and_budget(paused_source):
    fixture = paused_source
    proof = pause.inspect_pause_source(fixture.source)
    assert proof['max_calls'] == 20 and proof['seconds'] == 598
    assert proof['metrics']['model_calls'] == 0 and proof['metrics']['charged_micro'] == 0
    assert proof['completed_semantic_keys'] == ['already-completed-key']
    assert proof['session_files'] == ['home/sessions/session-offline/session.v4.jsonl.zstd']
    assert pause.verify_pause_proof(proof)['files'] == proof['files']


@pytest.mark.parametrize('location', ['source', 'workspace'])
@pytest.mark.parametrize('mutation', ['bytes', 'mtime'])
def test_old_bytes_and_mtime_are_both_immutable(paused_source, location, mutation):
    fixture = paused_source
    proof = pause.inspect_pause_source(fixture.source)
    target = fixture.source / 'stdout.jsonl' if location == 'source' else fixture.workspace / 'inputs/original.txt'
    previous = target.stat()
    if mutation == 'bytes':
        target.write_bytes(target.read_bytes() + b'changed')
    else:
        os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
    with pytest.raises(ValueError, match='prefix_changed'):
        pause.verify_pause_proof(proof)


def test_new_run_file_is_not_a_permitted_continuation_output(paused_source):
    proof = pause.inspect_pause_source(paused_source.source)
    (paused_source.source / 'unexpected-new-file.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='run_inventory_changed'):
        pause.verify_pause_proof(proof)


def test_completed_keys_cannot_change_without_old_file_changes(paused_source):
    proof = pause.inspect_pause_source(paused_source.source)
    paused_source.actor_proof['completed_semantic_keys'] = ['other-key']
    with pytest.raises(ValueError, match='source_changed'):
        pause.verify_pause_proof(proof)


@pytest.mark.parametrize('mutation', ['existing_bytes', 'added_file'])
def test_session_files_cannot_be_modified_or_added(paused_source, mutation):
    proof = pause.inspect_pause_source(paused_source.source)
    if mutation == 'existing_bytes':
        paused_source.session_file.write_bytes(b'other session history')
    else:
        (paused_source.session_file.parent / 'new-metadata.json').write_bytes(b'{}')
    with pytest.raises(ValueError, match='prefix_changed|run_inventory_changed'):
        pause.verify_pause_proof(proof)


def test_only_registered_child_output_additions_are_allowed(paused_source, tmp_path):
    proof = pause.inspect_pause_source(paused_source.source)
    child = tmp_path / 'tasks' / ('b' * 32)
    writable = pause.register_resume(proof, child)
    report = writable / 'nested/report.txt'
    report.parent.mkdir()
    report.write_bytes(b'new child report')
    fresh = pause.verify_pause_proof(proof)
    assert fresh['files'] == proof['files']
    assert fresh['workspace_prefix'].keys() - proof['workspace_prefix'].keys() == {
        f'outputs/continuation-{child.name}/nested/report.txt'}
    (paused_source.workspace / 'outputs/unregistered.txt').write_bytes(b'not approved')
    with pytest.raises(ValueError, match='workspace_addition_unapproved'):
        pause.verify_pause_proof(proof)


def test_v2_claim_keeps_same_owned_child_output_prefix_and_old_files(paused_source, tmp_path):
    proof = pause.inspect_pause_source(paused_source.source)
    source_before = pause._inventory(paused_source.source)
    child = tmp_path / 'tasks' / ('b' * 32)
    writable = pause.register_resume(proof, child, prompt_version=2)
    (writable / 'new-only.txt').write_bytes(b'new child output')
    fresh = pause.verify_pause_proof(proof)
    assert fresh['files'] == proof['files'] and pause._inventory(paused_source.source) == source_before
    assert set(fresh['workspace_prefix']) - set(proof['workspace_prefix']) == {
        f'outputs/continuation-{child.name}/new-only.txt'}
    claim_file = pause._claim_path(proof['source'])
    claim = json.loads(claim_file.read_text(encoding='utf-8'))
    claim['agent_desktop_resume_prompt_version'] = True
    save(claim_file, claim)
    with pytest.raises(ValueError, match='prompt_version_invalid'):
        pause.verify_pause_proof(proof)


def test_prepare_second_resume_rejected_before_claim_or_source_inspection(tmp_path, monkeypatch):
    base = tmp_path / 'tasks'
    base.mkdir()
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'claims')
    record = {'agent_desktop_resume': {'source': str(tmp_path / 'parent/run')}}
    monkeypatch.setattr(tasks.NativeTaskStore, '_submission', lambda self, task_id: deepcopy(record))
    monkeypatch.setattr(pause, 'inspect_pause_source', lambda *args: pytest.fail('Second generation inspected'))
    monkeypatch.setattr(pause, 'register_resume', lambda *args: pytest.fail('Second generation claimed'))
    with pytest.raises(ValueError, match='single_generation_only'):
        tasks.NativeTaskStore(base).prepare_agent_desktop_resume('a' * 32)
    assert list(base.iterdir()) == [] and not pause.CLAIMS.exists()


@pytest.mark.parametrize('field', ['writable_root', 'source', 'request_sha256', 'child'])
def test_changed_claim_cannot_broaden_registered_child_output_prefix(paused_source, tmp_path, field):
    proof = pause.inspect_pause_source(paused_source.source)
    child = tmp_path / 'tasks' / ('b' * 32)
    writable = pause.register_resume(proof, child)
    claim_file = pause._claim_path(paused_source.source)
    changed = json.loads(claim_file.read_text(encoding='utf-8'))
    changes = {'writable_root': str(paused_source.workspace), 'source': str(tmp_path / 'other-source/run'),
               'request_sha256': '0' * 64, 'child': str(tmp_path / 'tasks' / ('c' * 32))}
    changed[field] = changes[field]
    save(claim_file, changed)
    addition = paused_source.workspace / 'outputs/unregistered.txt' if field == 'writable_root' else writable / 'report.txt'
    addition.write_bytes(b'claim changed after registration')
    with pytest.raises(ValueError):
        pause.verify_pause_proof(proof)


@pytest.fixture
def resource_gate(tmp_path, monkeypatch):
    from agent_service import dsh_trial
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    task_id = 'd' * 32
    scope = {'resource_windows': [{'hwnd': 123, 'pid': 456}]}
    record = {'id': task_id, 'task': '核对原已授权窗口', 'agent_desktop_scope': scope}
    monkeypatch.setattr(store, '_submission', lambda _: deepcopy(record))
    validated = []
    monkeypatch.setattr(actor, 'validate_scope', lambda value, task, live=False: validated.append(live))
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *a, **k: pytest.fail('Resource gate started a process'))
    return store, task_id, dsh_trial, validated


def test_prior_unknown_same_window_rejected_before_execution_claim(resource_gate, monkeypatch):
    store, task_id, trial, validated = resource_gate
    monkeypatch.setattr(trial, 'protected_resources', lambda _: ([{'owner_hwnd': 123, 'owner_pid': 456}], []))
    monkeypatch.setattr(tasks, 'write_new', lambda *a, **k: pytest.fail('Unknown resource reached a durable claim'))
    with pytest.raises(ValueError, match='native_agent_desktop_prior_unknown_resource'):
        store.execute(task_id)
    assert validated == [True]
    assert task_id not in store._running
    assert not (store._folder(task_id) / 'execution-claim.json').exists()


@pytest.mark.parametrize('blocked', [
    {'owner_hwnd': 124, 'owner_pid': 456},
    {'owner_hwnd': 123, 'owner_pid': 457},
])
def test_prior_unknown_other_window_does_not_reject_scope(resource_gate, monkeypatch, blocked):
    store, task_id, trial, validated = resource_gate
    monkeypatch.setattr(trial, 'protected_resources', lambda _: ([blocked], []))
    claims = []
    class ReachedExecutionClaim(Exception):
        pass
    def stop_at_claim(path, value):
        claims.append((path, value))
        raise ReachedExecutionClaim()
    monkeypatch.setattr(tasks, 'write_new', stop_at_claim)
    with pytest.raises(ReachedExecutionClaim):
        store.execute(task_id)
    assert validated == [True]
    assert len(claims) == 1 and claims[0][0] == store._folder(task_id) / 'execution-claim.json'
    assert claims[0][1]['automatic_replay'] is False
    assert task_id not in store._running


def test_long_windows_base_rejected_before_scope_probe_or_directory_creation(tmp_path, monkeypatch):
    # Model Windows only in this module; never change pathlib's global os.name.
    monkeypatch.setattr(tasks, 'os', SimpleNamespace(name='nt'))
    base = tmp_path / ('long-base-' + 'x' * len(str(tasks.DEFAULT_BASE)))
    assert len(str(base)) > len(str(tasks.DEFAULT_BASE))
    store = tasks.NativeTaskStore(base)
    monkeypatch.setattr(actor, 'validate_scope', lambda *a, **k: pytest.fail('Overlong base reached scope validation'))
    monkeypatch.setattr(tasks, '_source_outputs', lambda *a, **k: pytest.fail('Overlong base read source artifacts'))
    monkeypatch.setattr(tasks, 'write_new', lambda *a, **k: pytest.fail('Overlong base created task evidence'))
    with pytest.raises(ValueError, match='native_task_agent_desktop_base_path_too_long_use_default'):
        store.prepare('核对窗口', agent_desktop_scope={'schema': 1})
    assert not base.exists()
