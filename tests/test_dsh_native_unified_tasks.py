"""Unified task/launcher bindings over offline native executor fixtures; no API/UI."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service import dsh_native_tasks as tasks, dsh_native_unified as unified
from agent_service import dsh_native_scope as capability, dsh_trial
from agent_service.dsh_native_gateway import encoded
from agent_service.dsh_native_input import JSON_SHAPES_VERSION
from run_jarvis_native_dsh import load_unified_scope
from test_dsh_native_unified import setup, ctx, base_ctx, tmp_path, no_global_discovery, call
from test_dsh_native_office import outer
from test_dsh_native_tasks import native as ledger_native
from agent_service.dsh_native_input import project_request


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


@pytest.fixture
def prepared(setup, tmp_path, monkeypatch):
    job, approval, backend, calls = setup
    job.close()
    monkeypatch.setattr(dsh_trial, 'protected_resources', lambda *a: ([], []))
    monkeypatch.setattr(capability, 'CLAIMS', tmp_path / 'claims')
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare(approval['task'], unified_scope=approval)
    return store, record, backend


def owner(record):
    folder = Path(record['run_root']).parent
    save(folder / 'execution-claim.json', {'id': record['id'], 'automatic_replay': False,
        'submission_sha256': sha256(encoded(record)).hexdigest()})
    save(folder / 'case.json', {'windows': record['unified_scope']['windows']['windows'],
        'office': record['unified_scope']['office']})
    save(capability.CLAIMS / ('native-' + record['id'] + '.json'),
        {'output': str(folder), 'mode': 'dsh-native-scoped'})


def profile(record):
    root = Path(record['run_root'])
    root.mkdir(parents=True, exist_ok=True)
    config = {'profile': 'headless', 'runtimeRoot': str(tasks.ROOT / 'data/dsh-native-182/runtime'),
        'workspaceRoot': record['workspace'], 'evidenceRoot': str(root / 'tools'),
        'gatewayUrl': 'http://127.0.0.1:12345', 'tokenEnv': 'JARVIS_DSH_LOCAL_TOKEN',
        'model': 'gpt-6.1-terra', 'allowedBrowserHosts': [], 'windowsTools': unified.WINDOWS_TOOLS,
        'officeTools': unified.OFFICE_TOOLS, 'unifiedScope': unified.CONTRACT,
        'readOnlyContinuation': False, 'rpcTimeoutMs': 300000, 'browser': {'enabled': False, 'headless': True}}
    save(root / 'profile-input.json', config)
    command = [shutil.which('node'), str(Path(config['runtimeRoot']) / 'node_modules/@deepseek-ai/dsh/lib/bin.js'),
        '--profile', 'headless', '--patch', str(root / 'patch.json'), '--json', '--permission-mode',
        'workspace-write', '--approval-policy', 'never', '-']
    save(root / 'launch.json', {'command': command, 'task': record['original_executor_prompt'],
        'workspace': record['workspace'], 'automatic_tasks': False, 'production_model': 'existing CloudClient',
        'continuation_source': None, 'executor_task_root': record['executor_task_root'],
        'unified_scope': unified.frozen_scope(record['unified_scope'], record['original_executor_prompt'])})
    result = subprocess.run([shutil.which('node'), str(tasks.ROOT / 'integrations/dsh-native/profile.mjs'),
        str(root / 'profile-input.json'), str(root / 'patch.json')], capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    return root, config


def test_prepare_binds_new_scope_prompt_policy_and_both_resource_claims(prepared):
    store, record, _ = prepared
    assert store._submission(record['id']) == record
    assert record['budget_version'] == 5 and (record['max_calls'], record['seconds']) == (20, 600)
    assert record['input_policy'] == JSON_SHAPES_VERSION
    assert not any(key in record for key in ('capability_scope', 'office_scope', 'agent_desktop_scope'))
    assert '每批office_edit仅提出一个来源文件' in record['original_executor_prompt']
    owner(record)
    saved, binding, verify = load_unified_scope(Path(record['run_root']).parent / 'unified-scope.json',
        record['original_executor_prompt'], Path(record['run_root']), Path(record['workspace']), Path(record['executor_task_root']))
    assert saved == record and binding['approval'] == record['unified_scope']
    verify()
    claim = capability.CLAIMS / ('native-' + record['id'] + '.json')
    save(claim, {'output': record['executor_task_root'], 'mode': 'other'})
    with pytest.raises(ValueError, match='scope_owner_changed'):
        verify()


@pytest.mark.parametrize('damage', ['prompt', 'policy', 'executor_root', 'frozen', 'old_office', 'budget'])
def test_submission_rejects_changed_unified_authority(prepared, damage):
    store, record, _ = prepared
    folder = Path(record['run_root']).parent
    value = deepcopy(record)
    if damage == 'prompt': value['original_executor_prompt'] += 'changed'
    elif damage == 'policy': value['input_policy'] = 'native-exact-browser-tail-v1'
    elif damage == 'executor_root': value['executor_task_root'] = str(folder.parent)
    elif damage == 'old_office': value['office_scope'] = value['unified_scope']['office']
    elif damage == 'budget': value['seconds'] += 1
    else:
        save(folder / 'unified-scope.json', {'schema': 1})
    save(folder / 'submission.json', value)
    with pytest.raises(ValueError):
        store._submission(record['id'])


def test_new_scope_does_not_combine_old_scope_fields_or_pause_unstarted(prepared):
    store, record, _ = prepared
    for field, value in [('scope', record['unified_scope']['windows']), ('office_scope', record['unified_scope']['office'])]:
        with pytest.raises(ValueError, match='scope_exclusive'):
            store.prepare(record['task'], unified_scope=record['unified_scope'], **{field: value})
    with pytest.raises(ValueError, match='not_running'):
        store.pause_unified(record['id'])
    store._running.add(record['id'])
    assert store.pause_unified(record['id'])['kills_process'] is False
    marker = json.loads((Path(record['executor_task_root']) / 'unified-pause-request.json').read_bytes())
    assert marker == {'schema': 1, 'id': record['id'], 'run_root': record['run_root'],
        'submission_sha256': sha256(encoded(record)).hexdigest()}


def test_native_journals_pair_exactly_with_outer_unified_receipts(prepared):
    _, record, backend = prepared
    root, config = profile(record)
    job = unified.new_session(root, record['executor_task_root'],
        unified.frozen_scope(record['unified_scope'], record['original_executor_prompt']),
        record['original_executor_prompt'], backend=backend)
    try:
        for name in ('office_observe', 'desktop_observe'):
            result = call(job, name)
            outer(root, name, {}, name, result)
        job.seal()
        tasks._inspect_unified_permissions(root, config, record)
        _, sessions = tasks._tools(root, Path(record['workspace']))
        assert sessions == {'native-session'}
        path = root / 'tools/desktop_observe.intent.json'
        changed = json.loads(path.read_bytes())
        changed['arguments'] = {'foreign': 'not dispatched'}
        save(path, changed)
        with pytest.raises(ValueError, match='unified_receipts_changed'):
            tasks._tools(root, Path(record['workspace']))
    finally:
        job.close()


@pytest.mark.parametrize('damage', ['office_tools', 'windows_tools', 'contract', 'extra', 'patch',
    'executor_root', 'original_binding', 'continuation', 'command'])
def test_unified_permissions_reject_profile_launch_and_patch_changes(prepared, damage):
    _, record, _ = prepared
    root, config = profile(record)
    if damage in ('office_tools', 'windows_tools', 'contract', 'extra'):
        if damage == 'office_tools': config['officeTools'] = []
        elif damage == 'windows_tools': config['windowsTools'] = []
        elif damage == 'contract': config['unifiedScope'] = 'other'
        else: config['agentDesktop'] = {'enabled': True}
        save(root / 'profile-input.json', config)
    elif damage == 'patch':
        save(root / 'patch.json', {})
    else:
        launch = json.loads((root / 'launch.json').read_bytes())
        if damage == 'executor_root': launch['executor_task_root'] = str(root)
        elif damage == 'original_binding': launch['unified_scope']['prompt_sha256'] = '0' * 64
        elif damage == 'continuation': launch['continuation_source'] = str(root)
        else: launch['command'].append('--dangerous')
        save(root / 'launch.json', launch)
    with pytest.raises(ValueError, match='unified_'):
        tasks._inspect_unified_permissions(root, config, record)


def test_actual_isolated_ledger_projection_policy_is_taken_from_transport(ledger_native):
    root, _ = ledger_native()
    folder = next((root / 'gateway').glob('call-*'))
    request = json.loads((folder / 'request.json').read_bytes())
    wire, proof = project_request(request, JSON_SHAPES_VERSION)
    save(folder / 'wire-request.json', wire)
    save(folder / 'projection.json', proof)
    intent = json.loads((folder / 'intent.json').read_bytes())
    intent.update(wire_file_sha256=sha256((folder / 'wire-request.json').read_bytes()).hexdigest(),
        projection_file_sha256=sha256((folder / 'projection.json').read_bytes()).hexdigest())
    save(folder / 'intent.json', intent)
    path = root / 'gateway/transport.json'
    configuration = json.loads(path.read_bytes())
    configuration['input_policy'] = JSON_SHAPES_VERSION
    save(path, configuration)
    supervisor = json.loads((root / 'supervisor-result.json').read_bytes())
    assert tasks._calls(root, supervisor)['paid_calls'] == 1
    del configuration['input_policy']
    save(path, configuration)
    with pytest.raises(ValueError, match='projection_changed'):
        tasks._calls(root, supervisor)


@pytest.fixture
def resumed_owner(prepared, monkeypatch):
    from agent_service import dsh_native_unified_pause as pause
    from agent_service.dsh_native_agent_pause import _inventory
    store, parent, backend = prepared
    source = Path(parent['run_root'])
    source.mkdir()
    save(source / 'immutable-receipt.json', {'proof': 'parent bytes'})
    old_report = Path(parent['workspace']) / 'outputs/old-report.txt'
    old_report.write_text('Old report remains exact.', encoding='utf-8')
    proof = {'source': str(source), 'workspace': parent['workspace'], 'files': _inventory(source),
        'workspace_prefix': _inventory(Path(parent['workspace'])), 'request_sha256': 'f' * 64}
    child = deepcopy(parent)
    child_folder = store.base / ('e' * 32)
    child_folder.mkdir()
    child.update(id=child_folder.name, run_root=str(child_folder / 'run'),
        task_file=str(child_folder / 'task.txt'), unified_resume=proof)
    prompt = 'Continue only the remaining approved targets.'
    Path(child['task_file']).write_text(prompt, encoding='utf-8')
    child['task_file_sha256'] = sha256(prompt.encode('utf-8')).hexdigest()
    save(child_folder / 'submission.json', child)
    save(child_folder / 'unified-scope.json', unified.frozen_scope(child['unified_scope'], child['original_executor_prompt']))
    owner(child)
    monkeypatch.setattr(tasks.NativeTaskStore, '_submission', lambda self, task_id: deepcopy(child))
    monkeypatch.setattr(pause, 'CLAIMS', store.base / 'resume-claims')
    save(pause._claim_path(source), pause._claim(proof, child_folder))
    def forbidden_recursive_scan(*args, **kwargs):
        raise AssertionError('hot guard must not scan the pending shared journal')
    monkeypatch.setattr(pause, 'verify_pause_proof', forbidden_recursive_scan)
    _, binding, verify = load_unified_scope(child_folder / 'unified-scope.json', prompt,
        Path(child['run_root']), Path(child['workspace']), Path(child['executor_task_root']))
    return child, binding, verify, backend, old_report


@pytest.mark.parametrize('damage', ['parent_bytes', 'old_workspace_bytes', 'resume_claim'])
def test_hot_resume_guard_rejects_changed_parent_or_claim_before_next_tool(resumed_owner, damage):
    from agent_service import dsh_native_unified_pause as pause
    child, binding, verify, backend, old_report = resumed_owner
    job = unified.new_session(child['run_root'], child['executor_task_root'], binding,
        child['original_executor_prompt'], verify=verify, backend=backend)
    try:
        assert call(job, 'office_observe')['state'] == 'observed'
        proof = child['unified_resume']
        if damage == 'parent_bytes':
            save(Path(proof['source']) / 'immutable-receipt.json', {'proof': 'tampered after launch'})
        elif damage == 'old_workspace_bytes':
            old_report.write_text('tampered after launch', encoding='utf-8')
        else:
            claim = pause._claim(proof, Path(child['run_root']).parent)
            claim['child'] = str(Path(child['run_root']).parent.parent / ('d' * 32))
            save(pause._claim_path(proof['source']), claim)
        before = set((Path(child['run_root']) / 'unified-calls').iterdir())
        with pytest.raises(ValueError, match='prefix_changed|resume_claim_changed'):
            call(job, 'desktop_observe', call_id='next-tool')
        assert set((Path(child['run_root']) / 'unified-calls').iterdir()) == before
    finally:
        job.close()


def test_hot_resume_guard_allows_child_files_and_pending_own_intent(resumed_owner):
    child, binding, verify, backend, _ = resumed_owner
    writable = Path(child['workspace']) / 'outputs' / ('continuation-' + child['id'])
    writable.mkdir()
    (writable / 'child-report.txt').write_text('New child evidence.', encoding='utf-8')
    job = unified.new_session(child['run_root'], child['executor_task_root'], binding,
        child['original_executor_prompt'], verify=verify, backend=backend)
    try:
        assert call(job, 'office_observe')['state'] == 'observed'
        pending = Path(child['executor_task_root']) / 'executor-state/office/requests/pending.intent.json'
        save(pending, {'state': 'owned pending request'})
        verify()
    finally:
        job.close()


@pytest.mark.parametrize('unified_child', [True, False])
def test_resume_handoff_replaces_only_unified_office_versions_and_keeps_reports(prepared, monkeypatch, unified_child):
    from agent_service import dsh_native_unified_pause as pause, dsh_native_agent_pause as agent_pause
    _, record, _ = prepared
    root = Path(record['run_root'])
    previous = root.parent.parent / 'previous/run'
    parent_office = [{'path': str(previous / 'old-word.docx')}, {'path': str(previous / 'original-excel.xlsx')}]
    current_office = [{'path': str(root / 'latest-word.docx')}, {'path': str(root / 'latest-excel.xlsx')}]
    parent_report = {'path': str(Path(record['workspace']) / 'outputs/parent-report.md')}
    child_report = {'path': str(Path(record['workspace']) / 'outputs/child-report.md')}
    proof = {'source': str(previous), 'artifacts': parent_office + [parent_report], 'history': [],
             'metrics': {'model_calls': 2, 'paid_calls': 2, 'total_tokens': 10, 'charged_micro': 1, 'elapsed_seconds': 3}}
    saved = deepcopy(record)
    if unified_child:
        saved['unified_resume'] = proof
        save(previous / 'unified-seal.json', {'proof': {'office': {'current_records': parent_office}}})
        config = {'workspaceRoot': record['workspace'], 'unifiedScope': unified.CONTRACT}
    else:
        for key in ('unified_scope', 'original_executor_prompt', 'executor_task_root', 'input_policy'):
            saved.pop(key)
        saved.update(agent_desktop_resume=proof, budget_version=4)
        config = {'workspaceRoot': record['workspace']}
    save(root.parent / 'submission.json', saved)
    save(root / 'profile-input.json', config)
    save(root / 'gateway/transport.json', {'max_calls': saved['max_calls'],
        **({'input_policy': JSON_SHAPES_VERSION} if unified_child else {})})
    monkeypatch.setattr(tasks.NativeTaskStore, '_submission', lambda *a: saved)
    monkeypatch.setattr(tasks, '_inspect_unified_permissions', lambda *a: None)
    monkeypatch.setattr(unified, 'inspect_unified', lambda *a, **kw: {'office': {
        'current_records': current_office, 'artifact_refs': []}})
    monkeypatch.setattr(tasks, '_terminal', lambda *a: ({'elapsed_seconds': 1}, {'sessionId': 'native-session'}))
    monkeypatch.setattr(tasks, '_tools', lambda *a, **kw: (current_office + [child_report], {'native-session'}))
    monkeypatch.setattr(tasks, '_calls', lambda *a, **kw: {
        'model_calls': 1, 'paid_calls': 1, 'total_tokens': 5, 'charged_micro': 1})
    monkeypatch.setattr(pause, 'verify_pause_proof', lambda value: value)
    monkeypatch.setattr(agent_pause, 'verify_pause_proof', lambda value: value)
    result = tasks._inspect_run_uncached(root)
    assert parent_report in result['artifacts'] and child_report in result['artifacts']
    assert all(row in result['artifacts'] for row in current_office)
    assert all((row in result['artifacts']) is not unified_child for row in parent_office)
    assert result['metrics']['model_calls'] == 3 and result['metrics']['elapsed_seconds'] == 4
