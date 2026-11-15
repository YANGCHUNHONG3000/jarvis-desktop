"""Offline native-tool/approval bridge checks, not native Office acceptance."""
from copy import deepcopy
import json
from pathlib import Path
import threading
import time

import pytest

from agent_service import dsh_native_office as native, dsh_native_scope as capability
from agent_service.computer import digest, write_new
from test_dsh_office import ctx as base_ctx
from test_dsh_native_scope import profile, put


@pytest.fixture
def tmp_path(tmp_path_factory):
    # Native child seal paths include session and plan hashes. Keep the offline
    # fixture under Windows' legacy path limit as the production task root does.
    return tmp_path_factory.mktemp('no')


@pytest.fixture
def ctx(base_ctx, monkeypatch):
    original = native.office.OfficeSession
    fixture_session = base_ctx[0]
    class OfflineSession(original):
        def __init__(self, *args, **kwargs):
            kwargs.update(task_base=fixture_session.task_base, store=fixture_session.store)
            super().__init__(*args, **kwargs)
    monkeypatch.setattr(native.office, 'OfficeSession', OfflineSession)
    return base_ctx


def setup_native(ctx, tmp_path):
    _, records, selected, calls = ctx
    selected = deepcopy(selected)
    for source in selected:
        for row in source['locations']:
            row.pop('allowed_after')
    approval = native.prepare_office('确认预算、金额改15、状态已确认', records, selected)
    prompt = 'Original instruction and authorized native Office context'
    root, workspace = tmp_path / 'native', tmp_path / 'workspace'
    root.mkdir(); workspace.mkdir()
    (root / 'tools').mkdir()
    frozen = native.frozen_scope(approval, prompt)
    session = native.new_session(root, frozen, prompt)
    profile(root, workspace, capability.prepare_scope(approval['task']), prompt)
    config_path = root / 'profile-input.json'
    config = json.loads(config_path.read_text('utf-8'))
    config.update(officeTools=native.TOOLS, rpcTimeoutMs=300000)
    put(config_path, config)
    # Recreate the actual patch after adding the two custom native tools.
    (root / 'patch.json').unlink()
    import shutil, subprocess
    subprocess.run([shutil.which('node'), str(Path(__file__).resolve().parents[1] /
        'integrations/dsh-native/profile.mjs'), str(config_path), str(root / 'patch.json')],
        check=True, capture_output=True)
    return session, approval, prompt, root, config, calls


def outer(root, name, args, call, result):
    value = {'isError': False, 'value': result, 'content': []}
    put(root / 'tools' / (call + '.intent.json'),
        {'name': name, 'arguments': args, 'call_id': call, 'session_id': 'native-session'})
    for suffix in ('result', 'final'):
        put(root / 'tools' / (call + '.' + suffix + '.json'), {'result': value, 'unknown': False})


def observe(session, root):
    result = session.handle('office_observe', {}, 'observe', call_id='observe')
    outer(root, 'office_observe', {}, 'observe', result)
    target = result['context']['files'][0]['content'][0]['target']
    return {'observation_id': result['observation_id'], 'changes': [{'target': target, 'after': '预算已确认'}]}


def edit_with_review(session, root, args, review):
    results, errors = [], []
    def operation():
        try:
            results.append(session.handle('office_edit', args, 'edit', call_id='edit'))
        except BaseException as exc:
            errors.append(exc)
    worker = threading.Thread(target=operation)
    worker.start()
    until = time.monotonic() + 4
    while not list((root / 'office-reviews').glob('*.request.json')) and worker.is_alive() and time.monotonic() < until:
        time.sleep(.01)
    if worker.is_alive():
        assert native.poll_reviews(root, review) == 1
    worker.join(timeout=4)
    assert not worker.is_alive() and not errors
    outer(root, 'office_edit', args, 'edit', results[0])
    return results[0]


def test_native_exact_review_and_child_receipts(ctx, tmp_path):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    args = observe(session, root)
    reviewed = []
    def review(plan):
        assert not calls
        assert plan['goal']['edits'][0]['spec']['changes'][0]['after'] == '预算已确认'
        reviewed.append(plan)
        return plan['sha256']
    result = edit_with_review(session, root, args, review)
    assert result['ok'] and len(calls) == len(reviewed) == 1, result
    proof = native.inspect_office(root, config, prompt, expected_scope=approved)
    assert proof['batch_count'] == 1 and proof['request_count'] == 2
    assert len(proof['requests']) == 2 and not proof['blocked_unknown']
    assert proof['current_records'][0]['path'] != approved['records'][0]['path']
    assert native.poll_reviews(root, review) == 0
    assert native.launch_arguments(approved, root / 'scope.json') == ['--office-scope', str(root / 'scope.json')]


def test_rejection_has_no_edit_and_remains_inspectable(ctx, tmp_path):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    result = edit_with_review(session, root, observe(session, root), lambda plan: None)
    assert result['state'] == 'blocked' and result['effects'] == 'none' and not calls
    proof = native.inspect_office(root, config, prompt, expected_scope=approved)
    assert proof['batch_count'] == 0 and proof['current_records'] == approved['records']


@pytest.mark.parametrize('damage', ['outer_arguments', 'outer_final', 'inner_seal', 'profile', 'prompt', 'approval_token'])
def test_native_office_rejects_changed_execution_evidence(ctx, tmp_path, damage):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    edit_with_review(session, root, observe(session, root), lambda plan: plan['sha256'])
    if damage == 'outer_arguments':
        path = root / 'tools/edit.intent.json'
        value = json.loads(path.read_text('utf-8')); value['arguments']['changes'][0]['after'] = 'tampered'
        put(path, value)
    elif damage == 'outer_final':
        (root / 'tools/edit.final.json').unlink()
    elif damage == 'inner_seal':
        (root / 'office/sealed-01.json').write_text('{}', encoding='utf-8')
    elif damage == 'profile':
        path = root / 'profile-input.json'
        value = json.loads(path.read_text('utf-8')); value['rpcTimeoutMs'] = 30000
        put(path, value)
    elif damage == 'prompt':
        prompt = 'different full prompt'
    else:
        path = next((root / 'office-reviews').glob('*.response.json'))
        value = json.loads(path.read_text('utf-8')); value['token'] = '0' * 32
        put(path, value)
    with pytest.raises((ValueError, FileNotFoundError)):
        native.inspect_office(root, config, prompt, expected_scope=approved)
    assert len(calls) == 1


def test_scope_rejects_other_task_modified_bytes_and_missing_qualification(ctx, tmp_path, monkeypatch):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    with pytest.raises(ValueError, match='scope_binding_changed'):
        native.validate_office(approved, 'other task')
    monkeypatch.setattr(native.office.adapter, 'status', lambda *a: {'mode': 'disabled', 'can_execute': False})
    assert native.validate_office(approved, approved['task']) == approved
    with pytest.raises(ValueError, match='qualification_required'):
        native.validate_office(approved, approved['task'], live=True)
    Path(approved['records'][0]['path']).write_bytes(b'changed')
    with pytest.raises(ValueError, match='source_changed'):
        native.validate_office(approved, approved['task'], live=True)
    assert not calls


def test_review_timeout_preserves_rejection_and_no_dispatch(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(native, 'REVIEW_SECONDS', 0)
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    args = observe(session, root)
    result = session.handle('office_edit', args, 'edit', call_id='edit')
    assert result['state'] == 'blocked' and result['effects'] == 'none' and not calls
    assert native.poll_reviews(root, lambda plan: pytest.fail('closed request')) == 0


def test_unknown_child_stops_and_cannot_be_replayed(ctx, tmp_path):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    args = observe(session, root)
    # An interrupted inner edit intent is durable unknown, not fresh permission.
    native.office._save(root / 'office/requests/0002.intent.json',
        {'schema': 1, 'request_id': 'pending', 'name': 'office_edit', 'arguments': args, 'call_id': 'pending'})
    assert session.handle('office_edit', args, 'other', call_id='other')['state'] == 'unknown'
    with pytest.raises(ValueError, match='unknown_no_replay'):
        native.inspect_office(root, config, prompt, expected_scope=approved)
    assert not calls


def test_office_scope_never_inferred_from_missing_tool_catalog(ctx, tmp_path):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    config.pop('officeTools')
    with pytest.raises(ValueError, match='launch_scope_changed'):
        native.inspect_office(root, config, prompt, expected_scope=approved)


def test_history_keeps_original_candidate_but_live_binding_does_not(ctx, tmp_path, monkeypatch):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    edit_with_review(session, root, observe(session, root), lambda plan: plan['sha256'])
    original = session.candidate
    monkeypatch.setattr(native.office.adapter, 'current_candidate', lambda: '0' * 64)
    proof = native.inspect_office(root, config, prompt, expected_scope=approved)
    assert proof['batch_count'] == 1
    assert native._session(root, native.frozen_scope(approved, prompt), historical=True).candidate == original
    with pytest.raises(ValueError, match='binding_changed'):
        native._session(root, native.frozen_scope(approved, prompt))
    assert len(calls) == 1


def test_raw_launcher_requires_existing_managed_claim(ctx, tmp_path, monkeypatch):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    from agent_service import dsh_gui_run
    from agent_service.dsh_native_gateway import encoded
    claims = tmp_path / 'claims'
    claims.mkdir()
    monkeypatch.setattr(dsh_gui_run, 'CLAIMS', claims)
    folder = tmp_path / ('b' * 32)
    folder.mkdir()
    frozen = native.frozen_scope(approved, prompt)
    scope_path = folder / 'office-scope.json'
    put(scope_path, frozen)
    (folder / 'task.txt').write_text(prompt, encoding='utf-8')
    record = {'id': folder.name, 'status': 'prepared', 'office_scope': approved, 'task': approved['task'],
        'task_file': str(folder / 'task.txt'), 'task_file_sha256': native.sha256((folder / 'task.txt').read_bytes()).hexdigest(),
        'run_root': str(folder / 'run'), 'workspace': str(folder / 'workspace')}
    put(folder / 'submission.json', record)
    with pytest.raises(FileNotFoundError):
        native.check_launch_owner(scope_path, frozen, prompt, folder / 'run')
    put(folder / 'execution-claim.json', {'id': folder.name, 'automatic_replay': False,
        'submission_sha256': native.sha256(encoded(record)).hexdigest()})
    put(claims / ('native-' + folder.name + '.json'), {'output': str(folder), 'mode': 'dsh-native-scoped'})
    put(folder / 'case.json', {'windows': [], 'office': approved})
    assert native.check_launch_owner(scope_path, frozen, prompt, folder / 'run') == record
    record['task'] = 'different task'
    put(folder / 'submission.json', record)
    with pytest.raises(ValueError, match='managed_launch_changed'):
        native.check_launch_owner(scope_path, frozen, prompt, folder / 'run')
    assert not calls


def test_gateway_office_schema_and_unknown_stop(ctx, tmp_path):
    from agent_service.dsh_native_gateway import NativeGateway, serve
    import requests
    class Office:
        count = 0
        def tool_handler(self, value):
            self.count += 1
            return {'state': 'unknown', 'effects': 'unknown'}
    office = Office()
    gateway = NativeGateway(tmp_path / 'gw', client_factory=lambda: None, office=office)
    with serve(gateway) as url:
        headers = {'Authorization': 'Bearer ' + gateway.token}
        assert requests.post(url + '/jarvis/office', json={}).status_code == 403
        assert requests.post(url + '/jarvis/office', headers=headers,
            json={'name': 'desktop_step', 'arguments': {}, 'call_id': 'a'}).status_code == 400
        result = requests.post(url + '/jarvis/office', headers=headers,
            json={'name': 'office_edit', 'arguments': {}, 'call_id': 'a'})
        assert result.json()['state'] == 'unknown' and gateway.blocked and office.count == 1
        with pytest.raises(ValueError, match='office_unavailable'):
            gateway.office_call({'name': 'office_edit', 'arguments': {}, 'call_id': 'b'})


def test_managed_sources_cannot_drop_receipt_reference(ctx, tmp_path):
    _, approved, _, _, _, _ = setup_native(ctx, tmp_path)
    value = deepcopy(approved)
    managed = tmp_path / ('task-' + 'a' * 32) / 'edit' / 'edited-document.docx'
    managed.parent.mkdir(parents=True)
    managed.write_bytes(Path(value['records'][0]['path']).read_bytes())
    value['records'][0]['path'] = str(managed)
    value['sha256'] = digest({k: v for k, v in value.items() if k != 'sha256'})
    with pytest.raises(ValueError, match='source_generated_requires_reference'):
        native.validate_office(value, value['task'], live=True)


def test_wrong_ui_approval_never_publishes_consent(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(native, 'REVIEW_SECONDS', .3)
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    args = observe(session, root)
    results = []
    worker = threading.Thread(target=lambda: results.append(session.handle('office_edit', args, 'edit', call_id='edit')))
    worker.start()
    until = time.monotonic() + 3
    while not list((root / 'office-reviews').glob('*.request.json')) and worker.is_alive() and time.monotonic() < until:
        time.sleep(.01)
    with pytest.raises(ValueError, match='review_approval_changed'):
        native.poll_reviews(root, lambda plan: '0' * 64)
    worker.join(timeout=3)
    assert not worker.is_alive() and results[0]['effects'] == 'none' and not calls
    assert not list((root / 'office-reviews').glob('*.response.json'))


def test_source_change_during_review_is_not_dispatched(ctx, tmp_path):
    session, approved, prompt, root, config, calls = setup_native(ctx, tmp_path)
    def review(plan):
        Path(approved['records'][0]['path']).write_bytes(b'changed while reviewing')
        return plan['sha256']
    args = observe(session, root)
    results = []
    worker = threading.Thread(target=lambda: results.append(session.handle('office_edit', args, 'edit', call_id='edit')))
    worker.start()
    until = time.monotonic() + 3
    while not list((root / 'office-reviews').glob('*.request.json')) and worker.is_alive() and time.monotonic() < until:
        time.sleep(.01)
    with pytest.raises(ValueError, match='source_changed'):
        native.poll_reviews(root, review)
    # Stop the still waiting bridge immediately; it will record a rejection,
    # and the original source check prevents dispatch even if consent races.
    session.stop = lambda: True
    # Callback's stop closure is the one supplied to new_session, so publish an
    # explicit bound rejection rather than wait for the production timeout.
    path = next((root / 'office-reviews').glob('*.request.json'))
    request = json.loads(path.read_text('utf-8'))
    write_new(path.with_name(path.name.replace('.request.', '.response.')),
        {'token': request['token'], 'request_sha256': digest(request), 'approval': None})
    worker.join(timeout=3)
    assert not worker.is_alive() and results[0]['effects'] == 'none' and not calls


def test_office_failures_cannot_enter_automatic_or_manual_readonly_continuation(tmp_path, monkeypatch):
    from agent_service import dsh_native_resume as resume
    source = tmp_path / 'source'
    (source / 'gateway').mkdir(parents=True)
    put(source / 'gateway/transport.json', {'max_calls': 20})
    put(source / 'profile-input.json', {'officeTools': native.TOOLS})
    monkeypatch.setattr(resume, 'inspect_recovery_source', lambda path: {'production': True, 'completed_calls': 0})
    with pytest.raises(ValueError, match='office_source_not_supported'):
        resume.inspect_resume_source(source)
