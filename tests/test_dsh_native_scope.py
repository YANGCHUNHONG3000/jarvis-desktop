"""Offline approval, native-receipt and launch-permission checks; no UI/API."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import os

import pytest

from agent_service import dsh_native_scope as scope, dsh_native_tasks as tasks
from agent_service.computer import digest
from test_dsh_desktop import Backend, WINDOW, INSTRUCTION, step


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


@pytest.fixture
def local(tmp_path, monkeypatch):
    edge = tmp_path / 'msedge.exe'
    edge.write_bytes(b'offline executable identity fixture')
    monkeypatch.setattr(scope, '_edge', lambda: scope._file(edge))
    monkeypatch.setattr(scope, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(scope, 'AutoWindowsBackend', lambda: object())
    monkeypatch.setattr(scope, '_windows', lambda backend, stop, blocked: [deepcopy(WINDOW)])
    from agent_service import windows_visual_memory
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])
    return edge


@pytest.mark.parametrize('site', ['http://example.com', 'https://user@example.com',
    'https://example.com:443', 'localhost', '127.0.0.1', 'https://[::1]', '10.2.3.4',
    '*.example.com', 'https://example.com\\@private.local', 'example.local', 'example.internal'])
def test_sites_reject_private_and_implicit_permissions(local, site):
    with pytest.raises(ValueError, match='browser_sites_invalid'):
        scope.prepare_scope('read public page', site)


def test_site_scope_exact_task_explicit_domains_and_existing_edge(local):
    approved = scope.prepare_scope('read page', 'https://example.com/start example.org')
    assert approved['browser_hosts'] == ['example.com', 'example.org']
    assert approved['sites'] == ['https://example.com/start', 'https://example.org']
    assert approved['edge']['path'] == str(local)
    assert scope.validate_scope(approved, 'read page') == approved
    with pytest.raises(ValueError, match='scope_binding_changed'):
        scope.validate_scope(approved, 'different task')
    approved['browser_hosts'].append('other.org')
    with pytest.raises(ValueError, match='scope_binding_changed'):
        scope.validate_scope(approved, 'read page')


@pytest.mark.parametrize('removed', [False, True])
def test_browser_executable_change_preserves_history_but_rejects_dispatch(local, tmp_path, monkeypatch, removed):
    approved = scope.prepare_scope('read', 'example.org')
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('read', scope=approved)
    if removed:
        local.unlink()
    else:
        local.write_bytes(b'changed executable')
    assert scope.validate_scope(approved, 'read') == approved
    assert store.inspect(record['id'])['status'] == 'prepared'
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not launch'))
    with pytest.raises(ValueError, match='browser_executable_(changed|invalid)'):
        scope.validate_scope(approved, 'read', live=True)
    with pytest.raises(ValueError, match='browser_executable_(changed|invalid)'):
        store.execute(record['id'])
    assert not (store.base / record['id'] / 'execution-claim.json').exists()


def test_windows_use_original_discovery_and_stale_rejected_only_at_execute(local, monkeypatch, tmp_path):
    assert scope.discover_windows() == [WINDOW]
    approved = scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    assert approved['states'] == sorted(scope.DIRECT_STATES)
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare(INSTRUCTION, scope=approved)
    assert record['max_calls'] == 12 and record['seconds'] == 360
    monkeypatch.setattr(scope, '_windows', lambda *args: [])
    assert store.inspect(record['id'])['status'] == 'prepared'
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not launch'))
    with pytest.raises(ValueError, match='window_changed'):
        store.execute(record['id'])
    assert not (store.base / record['id'] / 'execution-claim.json').exists()
    with pytest.raises(ValueError, match='window_changed'):
        scope.prepare_scope(INSTRUCTION, windows=[WINDOW])


def test_window_and_scope_tamper_are_rejected(local, tmp_path):
    approved = scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare(INSTRUCTION, scope=approved)
    prompt = Path(record['task_file']).read_text('utf-8')
    frozen = json.loads((Path(record['task_file']).parent / 'windows-scope.json').read_text('utf-8'))
    assert frozen['instruction'] == prompt and frozen['instruction'] != INSTRUCTION
    assert scope.launch_arguments(approved, 'frozen.json') == ['--windows-scope', 'frozen.json']
    frozen['windows'][0]['pid'] += 1
    put(Path(record['task_file']).parent / 'windows-scope.json', frozen)
    assert store.inspect(record['id'])['error'] == 'native_task_scope_binding_changed'
    with pytest.raises(ValueError, match='windows_scope_invalid'):
        scope.prepare_scope(INSTRUCTION, windows=[WINDOW, WINDOW])


def test_protected_owner_and_changed_evidence_refused(local, monkeypatch, tmp_path):
    blocked = [{'owner_hwnd': WINDOW['hwnd'], 'owner_pid': WINDOW['pid']}]
    monkeypatch.setattr(scope, 'protected_resources', lambda claims: (blocked, []))
    # The production _windows filters owners; preserve its implementation here.
    from agent_service.dsh_gui_run import _windows
    class Windows:
        def list_windows(self, stop):
            return [WINDOW]
    monkeypatch.setattr(scope, 'AutoWindowsBackend', Windows)
    monkeypatch.setattr(scope, '_windows', _windows)
    assert scope.discover_windows() == []
    with pytest.raises(ValueError, match='window_changed'):
        scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    evidence = tmp_path / 'old-result.json'
    evidence.write_bytes(b'old result')
    monkeypatch.setattr(scope, 'protected_resources', lambda claims: ([], [
        {'file': str(evidence), 'sha256': scope.sha256(evidence.read_bytes()).hexdigest()}]))
    approved = scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    evidence.write_bytes(b'changed result')
    with pytest.raises(ValueError, match='resource_evidence_changed'):
        scope.validate_scope(approved, INSTRUCTION)


def test_empty_scope_preserves_file_budget_and_new_task_has_no_permissions(local, tmp_path):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    first = store.prepare('file task', scope=scope.prepare_scope('file task'))
    assert first['max_calls'] == 20 and first['seconds'] == 240 and first['budget_version'] == 1
    second = store.prepare('next task')
    assert 'capability_scope' not in second
    with pytest.raises(ValueError, match='scope_binding_changed'):
        store.prepare('new task', scope=scope.prepare_scope('old task', 'example.org'))


def profile(root, workspace, approved, prompt):
    browser = {'enabled': bool(approved['browser_hosts']), 'headless': True}
    if approved['edge']:
        browser['executablePath'] = approved['edge']['path']
    put(root / 'profile-input.json', {'profile': 'headless',
        'runtimeRoot': str(tasks.ROOT / 'data/dsh-native-182/runtime'), 'workspaceRoot': str(workspace),
        'evidenceRoot': str(root / 'tools'), 'gatewayUrl': 'http://127.0.0.1:12345',
        'tokenEnv': 'JARVIS_DSH_LOCAL_TOKEN', 'model': 'gpt-6.1-terra',
        'allowedBrowserHosts': approved['browser_hosts'], 'windowsTools': scope.DIRECT_TOOL_SPECS if approved['windows'] else [],
        'readOnlyContinuation': False, 'rpcTimeoutMs': 90000 if approved['windows'] else 30000, 'browser': browser})
    put(root / 'launch.json', {'command': [shutil.which('node'),
        str(tasks.ROOT / 'data/dsh-native-182/runtime/node_modules/@deepseek-ai/dsh/lib/bin.js'),
        '--profile', 'headless', '--patch', str(root / 'patch.json'),
        '--json', '--permission-mode', 'workspace-write', '--approval-policy', 'never', '-'],
        'workspace': str(workspace), 'task': prompt, 'automatic_tasks': False,
        'continuation_source': None, 'production_model': 'existing CloudClient'})
    generated = subprocess.run([shutil.which('node'), str(tasks.ROOT / 'integrations/dsh-native/profile.mjs'),
        str(root / 'profile-input.json'), str(root / 'patch.json')], capture_output=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    assert generated.returncode == 0, generated.stderr


@pytest.mark.parametrize('mutation', ['host', 'browser', 'tools', 'task', 'permission', 'extra', 'command', 'patch'])
def test_profile_and_launch_must_match_submission(local, tmp_path, mutation):
    approved = scope.prepare_scope('read', 'example.org')
    root, workspace = tmp_path / 'run', tmp_path / 'workspace'
    profile(root, workspace, approved, 'read')
    scope.inspect_permissions(root, approved, 'read', workspace)
    config = json.loads((root / 'profile-input.json').read_text('utf-8'))
    launch = json.loads((root / 'launch.json').read_text('utf-8'))
    if mutation == 'host':
        config['allowedBrowserHosts'] += ['other.org']
    elif mutation == 'browser':
        config['browser']['headless'] = False
    elif mutation == 'tools':
        config['windowsTools'] = scope.DIRECT_TOOL_SPECS
    elif mutation == 'task':
        launch['task'] = 'different'
    elif mutation == 'permission':
        launch['command'][-2] = 'always'
    elif mutation == 'extra':
        config['writableRoots'] = ['C:/']
    elif mutation == 'command':
        launch['command'][5] = str(root / 'other-patch.json')
    else:
        patch = json.loads((root / 'patch.json').read_text('utf-8'))
        patch.append({'id': 'tool-pwsh', 'disabled': False})
        put(root / 'patch.json', patch)
    put(root / 'profile-input.json', config)
    put(root / 'launch.json', launch)
    with pytest.raises(ValueError, match='launch_scope_changed|profile_patch_changed'):
        scope.inspect_permissions(root, approved, 'read', workspace)


def test_direct_inspection_uses_native_child_seal_and_never_reobserves(local, tmp_path, monkeypatch):
    approved = scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    root = tmp_path / 'run'
    profile(root, tmp_path / 'workspace', approved, INSTRUCTION)
    backend = Backend()
    job = scope.DirectDesktopSession(root / 'windows', INSTRUCTION, [WINDOW], backend,
        scope=scope.desktop_scope(approved, INSTRUCTION))
    packet = job.tool_handler({'request_id': 'o', 'call_id': 'o', 'name': 'desktop_observe', 'arguments': {}})
    result = job.tool_handler({'request_id': 's', 'call_id': 's', 'name': 'desktop_step', 'arguments': step(packet)})
    assert result['state'] == 'verified' and backend.actions == ['select']
    before = backend.observations, backend.actions[:]
    monkeypatch.setattr(scope, 'AutoWindowsBackend', lambda: pytest.fail('history must not discover'))
    proof = scope.inspect_permissions(root, approved, INSTRUCTION, tmp_path / 'workspace')
    assert proof['metrics']['actions'] == 1
    assert (backend.observations, backend.actions) == before
    seal = root / 'windows/sealed-01.json'
    changed = json.loads(seal.read_text('utf-8'))
    changed['summary_sha256'] = '0' * 64
    put(seal, changed)
    with pytest.raises(ValueError, match='evidence_changed'):
        scope.inspect_permissions(root, approved, INSTRUCTION, tmp_path / 'workspace')


def test_native_unknown_blocks_handoff_and_cannot_replay(local, tmp_path):
    approved = scope.prepare_scope(INSTRUCTION, windows=[WINDOW])
    root = tmp_path / 'run'
    profile(root, tmp_path / 'workspace', approved, INSTRUCTION)
    backend = Backend()
    job = scope.DirectDesktopSession(root / 'windows', INSTRUCTION, [WINDOW], backend,
        scope=scope.desktop_scope(approved, INSTRUCTION))
    packet = job.desktop_observe({}, 'o')
    backend.unknown = True
    assert job.desktop_step(step(packet), 's')['state'] == 'unknown'
    before = backend.observations, backend.actions[:]
    with pytest.raises(ValueError, match='windows_unknown_no_replay'):
        scope.inspect_permissions(root, approved, INSTRUCTION, tmp_path / 'workspace')
    assert job.desktop_step(step(packet), 's')['state'] == 'unknown'
    assert (backend.observations, backend.actions) == before


def test_unknown_native_task_claim_blocks_new_window_task_but_not_files_or_browser(local, tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare(INSTRUCTION, scope=scope.prepare_scope(INSTRUCTION, windows=[WINDOW]))
    root = Path(record['run_root'])
    prompt = Path(record['task_file']).read_text('utf-8')
    state = {'launches': 0, 'closed': False}

    class Input:
        closed = False
        def write(self, token):
            assert token == b'1'
        def close(self):
            self.closed = True

    class Process:
        stdin = Input()
        returncode = 1
        def __init__(self, *args, **kwargs):
            state['launches'] += 1
            assert (scope.CLAIMS / ('native-' + record['id'] + '.json')).is_file()
            put(root / 'profile-input.json', {'windowsTools': scope.DIRECT_TOOL_SPECS})
            backend = Backend()
            job = scope.DirectDesktopSession(root / 'windows', prompt, [WINDOW], backend,
                scope=scope.desktop_scope(record['capability_scope'], prompt))
            packet = job.desktop_observe({}, 'o')
            backend.unknown = True
            assert job.desktop_step(step(packet), 's')['state'] == 'unknown'
        def poll(self):
            return self.returncode
        def wait(self, timeout):
            return self.returncode

    class Owner:
        def __init__(self, process):
            pass
        def close(self):
            state['closed'] = True

    monkeypatch.setattr(tasks.subprocess, 'Popen', Process)
    monkeypatch.setattr(tasks, 'WindowsJob', Owner)
    result = store.execute(record['id'])
    assert result['status'] == 'failed' and state == {'launches': 1, 'closed': True}
    quarantined = json.loads((store.base / record['id'] / 'result.json').read_text('utf-8'))
    assert quarantined['desktop']['blocked'] is True
    from agent_service.dsh_gui_run import _windows
    class Windows:
        def list_windows(self, stop):
            return [WINDOW]
    monkeypatch.setattr(scope, '_windows', _windows)
    monkeypatch.setattr(scope, 'AutoWindowsBackend', Windows)
    assert scope.discover_windows() == []
    with pytest.raises(ValueError, match='window_changed'):
        scope.prepare_scope('new window task', windows=[WINDOW])
    with pytest.raises(FileExistsError):
        store.execute(record['id'])
    assert store.prepare('file only')['status'] == 'prepared'
    assert store.prepare('public only', scope=scope.prepare_scope('public only', 'example.org'))['status'] == 'prepared'
    assert state['launches'] == 1


def test_crlf_original_task_is_bound_exactly_but_final_prompt_matches_launcher(local, tmp_path):
    instruction = 'Select Documents\r\nthen expand Documents'
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    approved = scope.prepare_scope(instruction, windows=[WINDOW])
    record = store.prepare(instruction, scope=approved)
    raw = Path(record['task_file']).read_bytes()
    assert b'\r' not in raw
    assert record['task'] == approved['task'] == instruction
    assert store.inspect(record['id'])['status'] == 'prepared'
    frozen = json.loads((Path(record['task_file']).parent / 'windows-scope.json').read_text('utf-8'))
    assert frozen['instruction'] == Path(record['task_file']).read_text('utf-8-sig')
