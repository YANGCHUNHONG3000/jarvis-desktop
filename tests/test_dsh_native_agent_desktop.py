"""Guard contracts only: fixtures never start agent-desktop or touch the desktop."""
from copy import deepcopy
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from agent_service import dsh_native_agent_desktop as ad


WINDOW = {'id': 'w-123', 'title': '资料', 'app_name': 'explorer', 'pid': 42, 'process_instance': '42@1000'}
RESOURCE = {'hwnd': 123, 'pid': 42, 'title': '资料', 'created': '1000', 'image': 'C:/Windows/explorer.exe',
            'class_name': 'CabinetWClass', 'profile': 'explorer'}
NODE = {'ref_id': '@snap1:e1', 'name': '副本.xlsx', 'role': 'listitem',
        'available_actions': ['Select'], 'states': [], 'children': []}


def test_new_desktop_submission_binds_lossless_policy_and_keeps_legacy_readable(session, tmp_path, monkeypatch):
    from agent_service import dsh_native_tasks as tasks
    from agent_service.dsh_native_input import JSON_SHAPES_VERSION
    base = tmp_path / 'tasks'
    monkeypatch.setattr(tasks, 'DEFAULT_BASE', base)
    store = tasks.NativeTaskStore(base)
    record = store.prepare(session.task, agent_desktop_scope=session.scope)
    assert store._submission(record['id'])['input_policy'] == JSON_SHAPES_VERSION
    path = base / record['id'] / 'submission.json'
    original = json.loads(path.read_text('utf-8'))
    for policy in ('unknown-policy', None):
        path.write_text(json.dumps({**original, 'input_policy': policy}), encoding='utf-8')
        with pytest.raises(ValueError, match='input_policy_binding_changed'):
            store._submission(record['id'])
    legacy = {k: v for k, v in original.items() if k != 'input_policy'}
    path.write_text(json.dumps(legacy), encoding='utf-8')
    assert 'input_policy' not in store._submission(record['id'])
    # A dispatched v2 task cannot disguise itself as an old v1 submission.
    from hashlib import sha256
    from agent_service.dsh_native_gateway import encoded
    claim = {'submission_sha256': sha256(encoded(original)).hexdigest()}
    (path.parent / 'execution-claim.json').write_text(json.dumps(claim), encoding='utf-8')
    with pytest.raises(ValueError, match='native_task_submission_changed'):
        store._submission(record['id'])


def test_desktop_policy_does_not_enable_projection_for_unbound_file_tasks(tmp_path):
    from agent_service.dsh_native_tasks import NativeTaskStore
    from agent_service.dsh_native_input import JSON_SHAPES_VERSION
    store = NativeTaskStore(tmp_path / 'tasks')
    record = store.prepare('Read the workspace without desktop access.')
    path = Path(record['task_file']).parent / 'submission.json'
    path.write_text(json.dumps({**record, 'input_policy': JSON_SHAPES_VERSION}), encoding='utf-8')
    with pytest.raises(ValueError, match='input_policy_binding_changed'):
        store._submission(record['id'])


def snapshot(node=None):
    return {'ok': True, 'data': {'window': {'id': WINDOW['id'], 'title': WINDOW['title']},
                               'app': WINDOW['app_name'], 'snapshot_id': 'snap1', 'complete': True,
                               'tree': deepcopy(node or NODE)}}


def refmap(node=None):
    node = node or NODE
    return {'inner': {'@e1': {'name': node['name'], 'role': node['role'], 'pid': 42,
                            'process_instance': '42@1000', 'source_app': 'explorer',
                            'source_window_id': 'w-123', 'source_window_title': '资料'}}, 'counter': 1}


def raw(envelope):
    return {'isError': envelope['ok'] is not True,
            'value': {'content': [{'type': 'text', 'text': json.dumps(envelope)}],
                      'structuredContent': envelope, 'isError': envelope['ok'] is not True}}


def payload(phase, name, arguments, call_id, result=None):
    value = {'phase': phase, 'name': ad.PREFIX + name, 'arguments': arguments, 'call_id': call_id}
    if result is not None:
        value['result'] = result
    return value


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(ad, 'runtime_identity', lambda: {'path': str(ad.BINARY.resolve()),
                        'sha256': ad.BINARY_SHA, 'size': 4037120})
    monkeypatch.setattr(ad, '_schema', lambda: '1' * 64)
    monkeypatch.setattr(ad, '_resource_windows', lambda windows: [deepcopy(RESOURCE)])
    monkeypatch.setattr(ad, 'discover_windows', lambda home=None: [deepcopy(WINDOW)])
    scope = ad.prepare_scope('选中副本.xlsx，搜索季度；关闭网格线。', [WINDOW])
    run = tmp_path / 'run'
    run.mkdir()
    result = ad.new_session(run, scope, scope['task'])
    path = Path(result.config['home']) / 'snapshots/snap1/refmap.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(refmap()), encoding='utf-8')
    monkeypatch.setattr(ad, '_cli', lambda args, home: snapshot())
    return result


def finish(session, name, args, call_id, envelope):
    result = raw(envelope)
    response = session.tool_call(payload('after', name, args, call_id, result))
    tools = session.run_root / 'tools'
    tools.mkdir(exist_ok=True)
    stem = tools / call_id
    (tools / f'{call_id}.intent.json').write_text(json.dumps({'name': ad.PREFIX + name,
            'arguments': args, 'call_id': call_id, 'session_id': 'native'}), encoding='utf-8')
    for suffix in ('result', 'final'):
        (tools / f'{call_id}.{suffix}.json').write_text(json.dumps({'result': result,
            'unknown': response.get('unknown')}), encoding='utf-8')
    return response


def observe(session, call_id='s'):
    args = {'app': 'explorer', 'window_id': 'w-123', 'surface': 'window'}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, call_id)) == {'ok': True}
    assert finish(session, 'desktop_snapshot', args, call_id, snapshot())['verified'] is True


def menu_proof(window=None, resource=None):
    window, resource = window or WINDOW, resource or RESOURCE
    resource = {**resource, 'title': window['title']}
    root = int(window['id'][2:])
    return {'window': deepcopy(window), 'resource_window': deepcopy(resource), 'candidates': [
        {'hwnd': root, 'pid': window['pid'], 'owners': [root], 'tool': False},
        {'hwnd': 456, 'pid': window['pid'], 'owners': [456, root], 'tool': True}]}


@pytest.fixture
def menu_session(session, monkeypatch):
    scope = ad.prepare_scope(session.task, [WINDOW], observation_profile=ad.PROFILE,
                             execution_mode='foreground_allowed')
    run = session.run_root.parent / 'menu-run'
    run.mkdir()
    result = ad.new_session(run, scope, scope['task'])
    path = Path(result.config['home']) / 'snapshots/snap1/refmap.json'
    path.parent.mkdir(parents=True)
    mapping = refmap()
    mapping['inner']['@e1']['source_surface'] = 'menu'
    path.write_text(json.dumps(mapping), encoding='utf-8')
    monkeypatch.setattr(ad, '_menu_live', lambda window, resource: menu_proof(window, resource))
    return result


def observe_menu(session, call_id='menu'):
    args = {'window_id': WINDOW['id'], 'surface': 'menu'}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, call_id)) == {'ok': True}
    assert finish(session, 'desktop_snapshot', args, call_id, snapshot())['verified'] is True


def test_new_capability_profile_is_explicit_and_old_scope_exact(session):
    assert session.scope['schema'] == 1 and 'capability_profile' not in session.scope
    assert ad.prepare_scope(session.task, [WINDOW]) == session.scope
    scope = ad.prepare_scope(session.task, [WINDOW], observation_profile=ad.PROFILE,
                             execution_mode='background_required')
    assert scope['schema'] == 2
    assert scope['capability_profile'] == {'observation': ad.PROFILE,
            'execution_mode': 'background_required', 'background_mutations_verified': False}
    assert ad.validate_scope(scope, session.task) == scope
    changed = deepcopy(scope)
    changed['capability_profile']['background_mutations_verified'] = True
    with pytest.raises(ValueError, match='historical_capability_changed'):
        ad.validate_scope(changed, session.task)
    changed = deepcopy(session.scope)
    changed['capability_profile'] = scope['capability_profile']
    with pytest.raises(ValueError, match='historical_scope_changed'):
        ad.validate_scope(changed, session.task)


@pytest.mark.parametrize('profile,mode', [(ad.PROFILE, None), (None, 'foreground_allowed'),
    ('arbitrary-menu', 'foreground_allowed'), (ad.PROFILE, 'background')])
def test_invalid_profile_never_widens_scope(session, profile, mode):
    with pytest.raises(ValueError, match='capability_profile_invalid'):
        ad.prepare_scope(session.task, [WINDOW], observation_profile=profile, execution_mode=mode)


def test_old_scope_menu_refused_before_census(session, monkeypatch):
    monkeypatch.setattr(ad, '_menu_live', lambda *args: pytest.fail('legacy menu observation'))
    result = session.tool_call(payload('before', 'desktop_snapshot',
                                      {'window_id': WINDOW['id'], 'surface': 'menu'}, 'menu'))
    assert result['delivery'] == 'none' and result['unknown'] is False
    assert not (session.root / 'menu/actual.json').exists()


def test_owned_menu_readonly_reconciles_without_native_access(menu_session, monkeypatch):
    observe_menu(menu_session)
    assert menu_session.refs['@snap1:e1']['surface'] == 'menu'
    assert menu_session.config['schema'] == 2
    assert menu_session.config['capability_profile'] == menu_session.scope['capability_profile']
    assert menu_session.tool_call({'phase': 'final'})['verified']
    monkeypatch.setattr(ad, '_menu_live', lambda *args: pytest.fail('historical census'))
    monkeypatch.setattr(ad, '_cli', lambda *args: pytest.fail('historical CLI'))
    history = ad.inspect_agent_desktop(menu_session.run_root)
    assert history['metrics']['calls'] == 1
    assert history['metrics']['actions'] == 0


@pytest.mark.parametrize('name,args', [
    ('desktop_select', {'ref_id': '@snap1:e1', 'value': NODE['name']}),
    ('desktop_check', {'ref_id': '@snap1:e1'}),
    ('desktop_get', {'ref_id': '@snap1:e1', 'property': 'title'}),
    ('desktop_is', {'ref_id': '@snap1:e1', 'property': 'checked'}),
    ('desktop_snapshot', {'window_id': WINDOW['id'], 'surface': 'menu', 'root': '@snap1:e1'}),
    ('desktop_snapshot', {'window_id': WINDOW['id'], 'surface': 'window', 'root': '@snap1:e1'}),
    ('desktop_snapshot', {'window_id': 'w-999', 'surface': 'menu'}),
])
def test_menu_refs_never_escape_readonly_surface(menu_session, monkeypatch, name, args):
    observe_menu(menu_session)
    monkeypatch.setattr(ad, '_cli', lambda *args: pytest.fail('action/drill CLI'))
    result = menu_session.tool_call(payload('before', name, args, 'rejected'))
    assert result['ok'] is False and result['delivery'] == 'none' and not result['unknown']
    assert not (menu_session.root / 'rejected/actual.json').exists()
    ad.inspect_agent_desktop(menu_session.run_root, allow_unsealed=True)


@pytest.mark.parametrize('change', ['foreign_owner', 'pid', 'generation', 'cycle', 'missing_root', 'missing_link'])
def test_menu_owner_proof_rejects_same_pid_wrong_root_and_incomplete_chain(change):
    proof = menu_proof()
    if change == 'foreign_owner':
        proof['candidates'][1]['owners'][-1] = 999
    elif change == 'pid':
        proof['candidates'][1]['pid'] = 99
    elif change == 'generation':
        proof['resource_window']['created'] = 'recycled'
    elif change == 'cycle':
        proof['candidates'][1]['owners'] = [456, 456, 123]
    elif change == 'missing_root':
        proof['candidates'].pop(0)
    else:
        proof['candidates'][1]['owners'] = [456, 789, 123]
    with pytest.raises(ValueError, match='menu_owner_unproven'):
        ad._menu_proof(proof, WINDOW, RESOURCE)


def test_menu_census_failure_prevents_native_intent(menu_session, monkeypatch):
    def refuse(*args):
        raise ValueError('native_agent_desktop_menu_owner_unproven')
    monkeypatch.setattr(ad, '_menu_live', refuse)
    result = menu_session.tool_call(payload('before', 'desktop_snapshot',
                       {'window_id': WINDOW['id'], 'surface': 'menu'}, 'rejected'))
    assert not result['ok'] and not result['unknown'] and result['delivery'] == 'none'
    assert not (menu_session.root / 'rejected/actual.json').exists()


def test_menu_pool_changes_after_dispatch_remain_unknown(menu_session, monkeypatch):
    args = {'window_id': WINDOW['id'], 'surface': 'menu'}
    assert menu_session.tool_call(payload('before', 'desktop_snapshot', args, 'race'))['ok']
    changed = menu_proof()
    changed['candidates'].pop()
    monkeypatch.setattr(ad, '_menu_live', lambda *args: changed)
    result = finish(menu_session, 'desktop_snapshot', args, 'race', snapshot())
    assert result['unknown'] and not result['verified']
    assert menu_session.tool_call({'phase': 'model'})['unknown']
    with pytest.raises(ValueError):
        ad.inspect_agent_desktop(menu_session.run_root, allow_unsealed=True)


def test_menu_refmap_must_explicitly_name_menu_surface(menu_session):
    path = Path(menu_session.config['home']) / 'snapshots/snap1/refmap.json'
    path.write_text(json.dumps(refmap()), encoding='utf-8')
    args = {'window_id': WINDOW['id'], 'surface': 'menu'}
    assert menu_session.tool_call(payload('before', 'desktop_snapshot', args, 'wrong'))['ok']
    result = finish(menu_session, 'desktop_snapshot', args, 'wrong', snapshot())
    assert result['unknown'] and 'native_ref_owner_changed' in result['error']


@pytest.mark.parametrize('tool', [name for name in ad.TOOLS if name not in ad.READS])
def test_background_mutations_refused_before_any_native_observation(session, monkeypatch, tool):
    scope = ad.prepare_scope(session.task, [WINDOW], observation_profile=ad.PROFILE,
                             execution_mode='background_required')
    run = session.run_root.parent / 'background-run'
    run.mkdir()
    background = ad.new_session(run, scope, scope['task'])
    monkeypatch.setattr(ad, 'discover_windows', lambda *args: pytest.fail('mutation window observation'))
    monkeypatch.setattr(ad, '_cli', lambda *args: pytest.fail('mutation native CLI'))
    args = {'ref_id': '@unknown:e1'}
    result = background.tool_call(payload('before', tool, args, 'rejected'))
    assert result['error'] == 'native_agent_desktop_background_mutation_unverified'
    assert result['delivery'] == 'none' and result['unknown'] is False
    assert not (background.root / 'rejected/actual.json').exists()
    assert ad.inspect_agent_desktop(run, allow_unsealed=True)['metrics']['known_none'] == 1


@pytest.mark.parametrize('unsafe', [None, 'unowned_same_pid', 'foreign_owner', 'owner_cycle'])
def test_native_menu_census_checks_every_top_level_owner_without_content_reads(monkeypatch, unsafe):
    from agent_service import computer_uia as uia
    rechecks = []
    monkeypatch.setattr(uia, '_native', nullcontext)
    monkeypatch.setattr(uia, '_identity', lambda hwnd: deepcopy(RESOURCE))
    monkeypatch.setattr(uia, '_recheck', lambda identity: rechecks.append(identity))
    owners = {456: 123}
    pids = {123: 42, 456: 42, 789: 99}
    if unsafe == 'unowned_same_pid':
        owners[456] = 0
    elif unsafe == 'foreign_owner':
        owners[456] = 789
    elif unsafe == 'owner_cycle':
        owners[456] = 456
    def enum(callback, parameter):
        for hwnd in (123, 456, 789):
            callback(hwnd, parameter)
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(EnumWindows=enum,
        GetWindow=lambda hwnd, flag: owners.get(hwnd, 0),
        GetWindowLong=lambda hwnd, flag: 0x80 if hwnd == 456 else 0))
    monkeypatch.setitem(sys.modules, 'win32process', SimpleNamespace(
        GetWindowThreadProcessId=lambda hwnd: (1, pids[hwnd])))
    if unsafe:
        with pytest.raises(ValueError, match='menu_owner_unproven'):
            ad._menu_native(WINDOW, RESOURCE)
    else:
        assert ad._menu_native(WINDOW, RESOURCE) == menu_proof()
        assert rechecks == [RESOURCE]


@pytest.mark.parametrize('tamper', ['owner', 'surface', 'config'])
def test_historical_menu_and_profile_cannot_be_relabelled(menu_session, tamper):
    observe_menu(menu_session)
    if tamper == 'owner':
        path = menu_session.root / 'menu/menu-owner.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        value['candidates'][1]['owners'][-1] = 999
    elif tamper == 'surface':
        path = menu_session.root / 'menu/refmap.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        del value['inner']['@e1']['source_surface']
    else:
        path = menu_session.root / 'config.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        value['capability_profile']['execution_mode'] = 'background_required'
    path.write_text(json.dumps(value), encoding='utf-8')
    with pytest.raises(ValueError):
        ad.inspect_agent_desktop(menu_session.run_root, allow_unsealed=True)


def test_menu_status_worker_uses_established_desktop_python_and_strict_proof(monkeypatch):
    import run_jarvis_desktop
    monkeypatch.setattr(run_jarvis_desktop, 'desktop_python', lambda: 'desktop-python')
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'status': menu_proof()}).encode())
    monkeypatch.setattr(ad.subprocess, 'run', run)
    assert ad._menu_live(WINDOW, RESOURCE) == menu_proof()
    argv, kwargs = calls[0]
    assert argv == ['desktop-python', '-B', '-m', 'agent_service.dsh_native_agent_desktop', '--menu-owner-status']
    assert json.loads(kwargs['input']) == {'window': WINDOW, 'resource_window': RESOURCE}
    assert kwargs['timeout'] == 22 and kwargs['capture_output'] is True
    monkeypatch.setattr(ad.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps({'ok': True, 'status': {}}).encode()))
    with pytest.raises(ValueError, match='menu_owner_unproven'):
        ad._menu_live(WINDOW, RESOURCE)


def test_scope_original_task_and_readonly_validation(session, monkeypatch):
    monkeypatch.setattr(ad, '_resource_windows', lambda windows: pytest.fail('live resource inspection'))
    monkeypatch.setattr(ad, 'discover_windows', lambda home=None: pytest.fail('live CLI'))
    assert ad.validate_scope(session.scope, session.task) == session.scope
    changed = deepcopy(session.scope)
    changed['task'] += ' changed'
    with pytest.raises(ValueError, match='task_changed'):
        ad.validate_scope(changed, session.task)


@pytest.mark.parametrize('name,args', [
    ('desktop_click', {'ref_id': '@snap1:e1'}),
    ('desktop_snapshot', {'app': 'explorer'}),
    ('desktop_snapshot', {'app': 'explorer', 'window_id': 'w-123', 'surface': 'desktop'}),
    ('desktop_snapshot', {'app': 'explorer', 'window_id': 'w-124'}),
    ('desktop_get', {'ref_id': '@snap1:e1'}),
    ('desktop_select', {'ref_id': 'e1', 'value': '副本.xlsx'}),
])
def test_pre_dispatch_refusal_has_no_intent(session, name, args):
    result = session.tool_call(payload('before', name, args, 'rejected'))
    assert result['ok'] is False and result['delivery'] == 'none' and result['unknown'] is False
    assert not (session.root / 'rejected/actual.json').exists()
    history = ad.inspect_agent_desktop(session.run_root, session.configuration(), allow_unsealed=True)
    assert history['known_none_call_ids'] == ['rejected']


def test_snapshot_owner_requires_native_process_proof(session):
    envelope = snapshot()
    changed = refmap()
    changed['inner']['@e1']['process_instance'] = 'reused PID'
    with pytest.raises(ValueError, match='native_ref_owner'):
        ad._snapshot(envelope, WINDOW, changed)


def test_snapshot_and_history_never_call_cli(session, monkeypatch):
    observe(session)
    monkeypatch.setattr(ad, '_cli', lambda *args: pytest.fail('history invoked CLI'))
    monkeypatch.setattr(ad, 'runtime_identity', lambda: pytest.fail('history read current runtime'))
    assert ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)['tool_call_ids'] == ['s']


def test_action_requires_fresh_exact_self_selection(session, monkeypatch):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': 'other.xlsx'}
    result = session.tool_call(payload('before', 'desktop_select', args, 'bad'))
    assert result['ok'] is False and 'container_select_denied' in result['error']
    assert not (session.root / 'bad/actual.json').exists()


def test_cache_cannot_noop_negative_state(session, monkeypatch):
    observe(session)
    node = deepcopy(NODE)
    node.update(name='网格线', role='checkbox', available_actions=['Toggle'], states=[])
    session.refs['@snap1:e1']['node'] = node
    path = Path(session.config['home']) / 'snapshots/snap1/refmap.json'
    path.write_text(json.dumps(refmap(node)), encoding='utf-8')
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(node))
    result = session.tool_call(payload('before', 'desktop_uncheck', {'ref_id': '@snap1:e1'}, 'off'))
    assert result == {'ok': True}
    assert 'noop_result' not in result


def test_positive_fresh_noop_is_explicit(session, monkeypatch):
    observe(session)
    node = deepcopy(NODE)
    node['states'] = ['selected']
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(node))
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    response = session.tool_call(payload('before', 'desktop_select', args, 'done'))
    assert response['noop_result']['jarvis_noop'] is True
    assert finish(session, 'desktop_select', args, 'done', response['noop_result']) == {
        'ok': True, 'unknown': False, 'verified': True}
    assert ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)['metrics']['noops'] == 1


def test_dispatched_unverified_locks_every_phase(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    assert session.tool_call(payload('before', 'desktop_select', args, 'act'))['ok']
    response = finish(session, 'desktop_select', args, 'act', {'ok': True, 'data': {
        'disposition': {'delivery': 'delivered_unverified'}}})
    assert response == {'ok': True, 'unknown': True, 'verified': False}
    assert session.tool_call({'phase': 'model'})['ok'] is False
    assert session.tool_call({'phase': 'final'})['ok'] is False
    assert session.tool_call(payload('before', 'desktop_get', {'ref_id': '@snap1:e1'}, 'read'))['ok'] is False
    with pytest.raises(ValueError, match='historical_unverified'):
        ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)


def test_delivered_verified_requires_scope_and_postcondition(session):
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    body = {'ok': True, 'data': {'action': 'select', 'disposition': {'delivery': 'delivered_verified'},
                               'details': {'verification_scope': 'element_state'},
                               'post_state': {'role': 'listitem', 'states': ['selected']}}}
    assert ad._verified('desktop_select', args, body)
    body['data']['post_state']['states'] = []
    assert not ad._verified('desktop_select', args, body)
    body['data']['post_state']['states'] = ['selected']
    del body['data']['details']
    assert not ad._verified('desktop_select', args, body)


def test_not_delivered_error_does_not_lock(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    assert session.tool_call(payload('before', 'desktop_select', args, 'act'))['ok']
    response = finish(session, 'desktop_select', args, 'act', {'ok': False, 'error': {
        'code': 'STALE_REF', 'disposition': {'delivery': 'not_delivered', 'retry': 'safe'}}})
    assert response == {'ok': True, 'unknown': False, 'verified': False}
    assert session.tool_call({'phase': 'model'})['ok']


@pytest.mark.parametrize('change', ['before', 'actual', 'native_result', 'native_refmap'])
def test_history_rejects_changed_provenance(session, change):
    observe(session)
    folder = session.root / 's'
    if change == 'native_result':
        path = session.run_root / 'tools/s.result.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        record['unknown'] = True
    elif change == 'native_refmap':
        path = folder / 'refmap.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        record['inner']['@e1']['source_window_id'] = 'w-999'
    else:
        path = folder / f'{change}.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        record['arguments']['window_id'] = 'w-999'
    path.write_text(json.dumps(record), encoding='utf-8')
    with pytest.raises(ValueError):
        ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)


def test_nonpassword_task_literal_search_only(session):
    node = {'role': 'edit', 'name': '搜索', 'available_actions': ['SetValue']}
    session._action_policy('desktop_set_value', {'value': '季度'}, node, WINDOW)
    wps = {**WINDOW, 'app_name': 'et'}
    with pytest.raises(ValueError, match='office_content'):
        session._action_policy('desktop_set_value', {'value': '季度'}, node, wps)
    with pytest.raises(ValueError, match='input_denied'):
        session._action_policy('desktop_set_value', {'value': 'not authorized'}, node, WINDOW)
    with pytest.raises(ValueError, match='input_denied'):
        session._action_policy('desktop_set_value', {'value': '季度'}, {**node, 'name': '密码'}, WINDOW)
    with pytest.raises(ValueError, match='input_denied'):
        session._action_policy('desktop_set_value', {'value': '季度'}, {**node, 'states': ['secure']}, WINDOW)


def test_pending_call_prevents_model_boundary(session):
    args = {'app': 'explorer', 'window_id': 'w-123'}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 'pending'))['ok']
    assert session.tool_call({'phase': 'model'})['ok'] is False
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 'next'))['ok'] is False
    assert session.tool_call(payload('after', 'desktop_snapshot', args, 'other', raw(snapshot())))['ok'] is False


def test_select_native_delivery_plus_independent_post_proof(session, monkeypatch):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    assert session.tool_call(payload('before', 'desktop_select', args, 'select')) == {'ok': True}
    node = deepcopy(NODE)
    node['states'] = ['selected']
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(node))
    envelope = {'ok': True, 'data': {'action': 'select',
                'steps': [{'label': 'SelectionItemPattern.Select', 'outcome': 'succeeded',
                           'mechanism': 'semantic_api', 'verified': True}],
                'disposition': {'delivery': 'delivered_verified', 'retry': 'unsafe'}}}
    assert finish(session, 'desktop_select', args, 'select', envelope) == {
        'ok': True, 'verified': True, 'unknown': False}
    assert 'post_state' not in envelope['data']
    history = ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)
    assert history['metrics']['proof_reads'] == 2
    assert history['metrics']['verified_actions'] == 1
    assert len(history['completed_semantic_keys']) == 1
    assert session.tool_call(payload('before', 'desktop_select', args, 'repeat'))['ok'] is False


def test_select_delivered_without_fresh_positive_post_locks(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    assert session.tool_call(payload('before', 'desktop_select', args, 'select')) == {'ok': True}
    envelope = {'ok': True, 'data': {'action': 'select', 'steps': [{'outcome': 'succeeded'}],
                                  'disposition': {'delivery': 'delivered_verified'}}}
    response = finish(session, 'desktop_select', args, 'select', envelope)
    assert response['unknown'] is True and response['verified'] is False
    assert (session.root / 'blocked.json').is_file()


def test_seed_completed_refuses_resume_replay(session):
    key = ad._canonical([WINDOW, NODE['name'], NODE['role'], 'desktop_select', NODE['name']])
    session.seed_completed([key])
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    response = session.tool_call(payload('before', 'desktop_select', args, 'repeat'))
    assert response['ok'] is False and 'completed_action_refused' in response['error']
    history = ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)
    assert history['completed_semantic_keys'] == [key]
    with pytest.raises(ValueError, match='completion_seed_invalid'):
        session.seed_completed([key])


def test_embedded_original_error_json_keeps_not_delivered_disposition():
    original = {'ok': False, 'error': {'code': 'STALE_REF',
                                      'disposition': {'delivery': 'not_delivered', 'retry': 'safe'}}}
    wrapped = {'isError': True, 'error': {'message': 'Tool call failed: ' + json.dumps(original)}}
    assert ad._envelope(wrapped) == original


def test_uncheck_original_verified_complete_negative_is_not_snapshot_noop():
    envelope = {'ok': True, 'data': {'action': 'uncheck', 'disposition': {'delivery': 'delivered_verified'},
                'details': {'verification_scope': 'element_state'}, 'post_state': {'role': 'checkbox', 'states': []}}}
    assert not ad._desired('desktop_uncheck', {}, {'states': []})
    assert ad._verified('desktop_uncheck', {}, envelope)
    del envelope['data']['post_state']['states']
    assert ad._verified('desktop_uncheck', {}, envelope, expected_role='checkbox')
    envelope['data']['disposition']['delivery'] = 'delivered_unverified'
    assert not ad._verified('desktop_uncheck', {}, envelope)


def test_strict_final_seal_and_pause_prefix(session):
    observe(session)
    assert ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)['ok']
    with pytest.raises(ValueError, match='task_unsealed'):
        ad.inspect_agent_desktop(session.run_root)
    assert session.tool_call({'phase': 'final'})['ok']
    assert ad.inspect_agent_desktop(session.run_root)['ok']
    args = {'ref_id': '@snap1:e1'}
    assert session.tool_call(payload('before', 'desktop_get', args, 'afterseal'))['ok'] is False
    assert not (session.root / 'afterseal').exists()
    assert ad.inspect_agent_desktop(session.run_root)['ok']


def test_not_delivered_original_error_is_reconcilable_but_not_verified(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    assert session.tool_call(payload('before', 'desktop_select', args, 'safe'))['ok']
    envelope = {'ok': False, 'error': {'code': 'STALE_REF',
                'disposition': {'delivery': 'not_delivered', 'retry': 'safe'}}}
    assert finish(session, 'desktop_select', args, 'safe', envelope)['unknown'] is False
    history = ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)
    assert history['known_none_call_ids'] == ['safe']
    assert history['metrics']['verified_actions'] == 0
    assert history['completed_semantic_keys'] == []


def test_forged_parent_noop_cannot_pass_historical_fresh_proof(session, monkeypatch):
    observe(session)
    node = deepcopy(NODE)
    node['states'] = ['selected']
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(node))
    args = {'ref_id': '@snap1:e1', 'value': '副本.xlsx'}
    before = session.tool_call(payload('before', 'desktop_select', args, 'noop'))
    finish(session, 'desktop_select', args, 'noop', before['noop_result'])
    path = session.root / 'noop/fresh-snapshot.json'
    changed = json.loads(path.read_text(encoding='utf-8'))
    changed['data']['tree']['states'] = []
    path.write_text(json.dumps(changed), encoding='utf-8')
    with pytest.raises(ValueError):
        ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)


def test_discovery_uses_only_pinned_metadata_and_filters_minimized(monkeypatch):
    monkeypatch.setattr(ad, '_cli', lambda args, home: {'ok': True, 'data': {'windows': [
        {**WINDOW, 'minimized': True}, {**WINDOW, 'visible': False},
        {**WINDOW, 'app_name': 'cmd.exe'}, WINDOW]}})
    assert ad.discover_windows('C:/isolated') == [WINDOW]


def test_wps_saved_false_still_requires_exact_active_identity(monkeypatch):
    from agent_service import computer_uia as uia, windows_file_dialog as dialog
    monkeypatch.setattr(uia, '_native', lambda: nullcontext())
    monkeypatch.setattr(uia, '_identity', lambda hwnd: deepcopy(RESOURCE))
    monkeypatch.setattr(uia, '_recheck', lambda resource: deepcopy(resource))
    monkeypatch.setattr(dialog, 'document_status', lambda window, path, check: {
        'active': True, 'saved': False, 'read_only': False})
    result = ad._document_native(WINDOW, {'path': 'C:/approved/book.xlsx'}, RESOURCE)
    assert result['saved'] is False and result['active'] is True
    with pytest.raises(ValueError, match='document_window_changed'):
        ad._document_native(WINDOW, {'path': 'C:/approved/book.xlsx'}, {**RESOURCE, 'created': 'other'})
    monkeypatch.setattr(dialog, 'document_status', lambda *args: {'active': False, 'saved': False})
    with pytest.raises(ValueError, match='document_not_bound'):
        ad._document_native(WINDOW, {'path': 'C:/approved/book.xlsx'}, RESOURCE)


def test_runtime_pin_rejects_changed_bytes_or_size(monkeypatch):
    identity = {'path': str(ad.BINARY.resolve()), 'sha256': ad.BINARY_SHA, 'size': 4037120}
    monkeypatch.setattr(ad, '_file', lambda path: deepcopy(identity))
    assert ad.runtime_identity() == identity
    identity['size'] -= 1
    with pytest.raises(ValueError, match='runtime_pin_changed'):
        ad.runtime_identity()


def test_original_bridge_exception_receipts_reconcile_only_same_envelope(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': NODE['name']}
    assert session.tool_call(payload('before', 'desktop_select', args, 'error'))['ok']
    envelope = {'ok': False, 'error': {'code': 'STALE_REF', 'disposition': {
        'delivery': 'not_delivered', 'retry': 'safe'}}}
    original = {'name': 'Error', 'message': json.dumps(envelope)}
    failure = {'isError': True, 'exception': True, 'error': original,
               'content': [{'type': 'text', 'text': original['message']}]}
    assert session.tool_call(payload('after', 'desktop_select', args, 'error', failure)) == {
        'ok': True, 'unknown': False, 'verified': False}
    tools = session.run_root / 'tools'
    (tools / 'error.intent.json').write_text(json.dumps({'name': ad.PREFIX + 'desktop_select',
        'arguments': args, 'call_id': 'error'}), encoding='utf-8')
    (tools / 'error.result.json').write_text(json.dumps({'unknown': False, 'error': original}), encoding='utf-8')
    final = {'isError': True, 'error': {'name': 'Error', 'message': 'Tool execution failed: ' + original['message']}}
    (tools / 'error.final.json').write_text(json.dumps({'unknown': False, 'result': final}), encoding='utf-8')
    assert ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)['known_none_call_ids'] == ['error']
    final['error']['message'] = json.dumps({'ok': False, 'error': {'code': 'different'}})
    (tools / 'error.final.json').write_text(json.dumps({'unknown': False, 'result': final}), encoding='utf-8')
    with pytest.raises(ValueError, match='native_result_changed'):
        ad.inspect_agent_desktop(session.run_root, allow_unsealed=True)


def test_real_drill_returns_new_root_ref_but_dispatch_preserves_original(session, monkeypatch):
    observe(session)
    new = deepcopy(NODE)
    new['ref_id'] = '@snap1:e8'
    native_map = refmap()
    native_map['inner']['@e8'] = deepcopy(native_map['inner']['@e1'])
    path = Path(session.config['home']) / 'snapshots/snap1/refmap.json'
    path.write_text(json.dumps(native_map), encoding='utf-8')
    commands = []
    def cli(args, home):
        commands.append(args)
        return snapshot(new)
    monkeypatch.setattr(ad, '_cli', cli)
    args = {'ref_id': '@snap1:e1', 'value': NODE['name']}
    assert session.tool_call(payload('before', 'desktop_select', args, 'drill')) == {'ok': True}
    actual = json.loads((session.root / 'drill/actual.json').read_text(encoding='utf-8'))
    assert actual['arguments']['ref_id'] == '@snap1:e1'
    assert actual['node']['ref_id'] == '@snap1:e8'
    assert commands[0][commands[0].index('--root') + 1] == '@snap1:e1'
    new['states'] = ['selected']
    envelope = {'ok': True, 'data': {'action': 'select', 'disposition': {'delivery': 'delivered_verified'},
        'steps': [{'label': 'SelectionItemPattern.Select', 'outcome': 'succeeded',
                   'mechanism': 'semantic_api', 'verified': True}]}}
    assert finish(session, 'desktop_select', args, 'drill', envelope)['verified']
    assert session.tool_call({'phase': 'final'})['ok']
    assert ad.inspect_agent_desktop(session.run_root)['metrics']['verified_actions'] == 1


def test_three_known_none_stops_before_model_without_unknown_and_final_seals(session):
    for i in range(3):
        assert session.tool_call(payload('before', 'desktop_click', {}, f'deny{i}'))['delivery'] == 'none'
    observe(session)  # An observation is useful evidence, not semantic progress.
    response = session.tool_call({'phase': 'model'})
    assert response['ok'] is False and response['safe_stop'] is True and response['unknown'] is False
    assert session.tool_call({'phase': 'final'})['ok'] is True
    history = ad.inspect_agent_desktop(session.run_root)
    assert history['metrics']['none_streak'] == 3 and history['metrics']['safe_stop'] is True


def test_unknown_precedes_no_progress_safe_stop(session):
    observe(session)
    args = {'ref_id': '@snap1:e1', 'value': NODE['name']}
    session.tool_call(payload('before', 'desktop_select', args, 'unknown'))
    finish(session, 'desktop_select', args, 'unknown', {'ok': True, 'data': {}})
    for i in range(3):
        session.tool_call(payload('before', 'desktop_get', {'ref_id': '@snap1:e1'}, f'deny{i}'))
    response = session.tool_call({'phase': 'model'})
    assert response['unknown'] is True and not response.get('safe_stop')


def test_native_already_in_state_proof_is_separate_noop_and_seals(session, monkeypatch):
    checkbox = {'ref_id': '@snap1:e1', 'name': '网格线', 'role': 'checkbox',
                'available_actions': ['Toggle']}
    native_map = refmap(checkbox)
    path = Path(session.config['home']) / 'snapshots/snap1/refmap.json'
    path.write_text(json.dumps(native_map), encoding='utf-8')
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(checkbox))
    args = {'app': 'explorer', 'window_id': 'w-123'}
    session.tool_call(payload('before', 'desktop_snapshot', args, 's'))
    finish(session, 'desktop_snapshot', args, 's', snapshot(checkbox))
    for i in range(2):
        session.tool_call(payload('before', 'desktop_click', {}, f'deny{i}'))
    args = {'ref_id': '@snap1:e1'}
    before = session.tool_call(payload('before', 'desktop_uncheck', args, 'off'))
    assert before == {'ok': True}  # Missing negative snapshot token cannot noop.
    envelope = {'ok': True, 'data': {'action': 'uncheck', 'disposition': {'delivery': 'not_delivered'},
        'steps': [{'label': 'AlreadyInState', 'outcome': 'skipped', 'mechanism': 'semantic_api', 'verified': True}],
        'details': {'verification_scope': 'element_state'}, 'post_state': {'role': 'checkbox'}}}
    assert finish(session, 'desktop_uncheck', args, 'off', envelope) == {
        'ok': True, 'verified': True, 'unknown': False, 'native_noop': True}
    assert session.tool_call({'phase': 'final'})['ok']
    history = ad.inspect_agent_desktop(session.run_root)
    assert history['metrics']['native_noops'] == 1 and history['metrics']['actions'] == 0
    assert history['metrics']['none_streak'] == 0 and len(history['completed_semantic_keys']) == 1


def test_parent_noop_completed_key_included_in_strict_seal(session, monkeypatch):
    observe(session)
    node = deepcopy(NODE)
    node['states'] = ['selected']
    monkeypatch.setattr(ad, '_cli', lambda *args: snapshot(node))
    args = {'ref_id': '@snap1:e1', 'value': NODE['name']}
    response = session.tool_call(payload('before', 'desktop_select', args, 'noop'))
    finish(session, 'desktop_select', args, 'noop', response['noop_result'])
    assert session.tool_call({'phase': 'final'})['ok']
    assert len(ad.inspect_agent_desktop(session.run_root)['completed_semantic_keys']) == 1


@pytest.fixture
def wps_session(tmp_path, monkeypatch):
    window = {**WINDOW, 'app_name': 'et.exe', 'title': 'book.xlsx - WPS'}
    resource = {**RESOURCE, 'title': window['title'], 'image': 'C:/WPS/et.exe', 'class_name': 'XLMAIN', 'profile': 'wps'}
    current = {**window, 'title': '* book.xlsx - WPS'}
    book = tmp_path / 'book.xlsx'
    book.write_bytes(b'original fixture workbook bytes')
    monkeypatch.setattr(ad, 'runtime_identity', lambda: {'path': str(ad.BINARY.resolve()), 'sha256': ad.BINARY_SHA, 'size': 4037120})
    monkeypatch.setattr(ad, '_schema', lambda: '1' * 64)
    monkeypatch.setattr(ad, '_resource_windows', lambda windows: [resource])
    monkeypatch.setattr(ad, 'discover_windows', lambda home=None: [deepcopy(current)])
    def document(window_arg, record, native):
        assert record['path'] == str(book.resolve()) and native == resource
        return {'active': True, 'saved': False, 'read_only': False}
    monkeypatch.setattr(ad, '_document_live', document)
    scope = ad.prepare_scope('关闭网格线并核对', [window], {'w-123': str(book)})
    run = tmp_path / 'wps-run'
    run.mkdir()
    result = ad.new_session(run, scope, scope['task'])
    native_map = refmap()
    native_map['inner']['@e1'].update(source_app='et.exe', source_window_title=window['title'])
    path = Path(result.config['home']) / 'snapshots/snap1/refmap.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(native_map), encoding='utf-8')
    envelope = snapshot()
    envelope['data'].update(app='et.exe', window={'id': current['id'], 'title': current['title']})
    monkeypatch.setattr(ad, '_cli', lambda *args: deepcopy(envelope))
    return result, envelope, window, current


def test_wps_same_full_document_accepts_observed_title_change_and_proves_history(wps_session):
    session, envelope, initial, current = wps_session
    args = {'app': 'et.exe', 'window_id': 'w-123'}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 's'))['ok']
    assert finish(session, 'desktop_snapshot', args, 's', envelope)['verified']
    proof = json.loads((session.root / 's/document.json').read_text(encoding='utf-8'))
    assert proof['initial_window'] == initial and proof['observed_window'] == current
    assert proof['status']['saved'] is False
    assert session.tool_call({'phase': 'final'})['ok']
    assert ad.inspect_agent_desktop(session.run_root, session.configuration())['ok']
    proof['document']['path'] = str(Path(proof['document']['path']).parent / 'other/book.xlsx')
    (session.root / 's/document.json').write_text(json.dumps(proof), encoding='utf-8')
    with pytest.raises(ValueError, match='historical_document_changed'):
        ad.inspect_agent_desktop(session.run_root)


@pytest.mark.parametrize('invalid_phase', [None, 'before', 'after'])
def test_owned_menu_keeps_wps_full_document_binding_before_and_after(wps_session, monkeypatch, invalid_phase):
    original, envelope, initial, current = wps_session
    book = original.scope['documents'][initial['id']]['path']
    scope = ad.prepare_scope(original.task, [initial], {initial['id']: book},
                             observation_profile=ad.PROFILE, execution_mode='foreground_allowed')
    run = original.run_root.parent / 'wps-menu-run'
    run.mkdir()
    session = ad.new_session(run, scope, scope['task'])
    source = Path(original.config['home']) / 'snapshots/snap1/refmap.json'
    mapping = json.loads(source.read_text(encoding='utf-8'))
    mapping['inner']['@e1']['source_surface'] = 'menu'
    dest = Path(session.config['home']) / 'snapshots/snap1/refmap.json'
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps(mapping), encoding='utf-8')
    monkeypatch.setattr(ad, '_menu_live', lambda window, resource: menu_proof(window, resource))
    document_reads = []
    def document(window, record, resource):
        phase = 'before' if not document_reads else 'after'
        document_reads.append((window, record, resource))
        return {'active': phase != invalid_phase, 'saved': False, 'read_only': False}
    monkeypatch.setattr(ad, '_document_live', document)
    args = {'window_id': initial['id'], 'surface': 'menu'}
    decision = session.tool_call(payload('before', 'desktop_snapshot', args, 'menu'))
    if invalid_phase == 'before':
        assert not decision['ok'] and not decision['unknown'] and decision['delivery'] == 'none'
        assert not (session.root / 'menu/actual.json').exists()
        return
    assert decision['ok']
    receipt = finish(session, 'desktop_snapshot', args, 'menu', envelope)
    assert receipt['verified'] is (invalid_phase is None)
    assert receipt['unknown'] is (invalid_phase == 'after')
    assert len(document_reads) == 2
    assert all(row[1]['path'] == book for row in document_reads)
    if invalid_phase is None:
        assert ad.inspect_agent_desktop(run, allow_unsealed=True)['metrics']['calls'] == 1
    else:
        with pytest.raises(ValueError):
            ad.inspect_agent_desktop(run, allow_unsealed=True)


def test_wps_same_basename_other_fullname_rejected_before_dispatch(wps_session, monkeypatch):
    session, envelope, initial, current = wps_session
    monkeypatch.setattr(ad, '_document_live', lambda *args: {'active': False, 'saved': None, 'read_only': None})
    args = {'app': 'et.exe', 'window_id': 'w-123'}
    response = session.tool_call(payload('before', 'desktop_snapshot', args, 'wrong-document'))
    assert response['ok'] is False and response['delivery'] == 'none'
    assert 'document_not_bound' in response['error']
    assert not (session.root / 'wrong-document/actual.json').exists()


def test_snapshot_optional_app_keeps_original_native_arguments_and_scope(session):
    args = {'window_id': 'w-123', 'max_depth': 6, 'compact': True, 'interactive_only': True}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 'without-app')) == {'ok': True}
    actual = json.loads((session.root / 'without-app/actual.json').read_text(encoding='utf-8'))
    assert actual['arguments'] == args and 'app' not in actual['arguments']
    assert actual['window'] == WINDOW
    assert finish(session, 'desktop_snapshot', args, 'without-app', snapshot())['verified'] is True
    assert session.tool_call({'phase': 'final'})['ok']
    assert ad.inspect_agent_desktop(session.run_root)['tool_call_ids'] == ['without-app']


@pytest.mark.parametrize('app', ['et.exe', None])
def test_snapshot_explicit_app_must_exactly_match_approved_window(session, app):
    args = {'window_id': 'w-123', 'app': app}
    response = session.tool_call(payload('before', 'desktop_snapshot', args, 'wrong-app'))
    assert response['ok'] is False and response['delivery'] == 'none'
    assert 'snapshot_scope_denied' in response['error']
    assert not (session.root / 'wrong-app/actual.json').exists()


def test_snapshot_without_app_still_rejects_other_native_owner(session):
    args = {'window_id': 'w-123'}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 'without-app'))['ok']
    wrong = snapshot()
    wrong['data']['app'] = 'et.exe'
    response = finish(session, 'desktop_snapshot', args, 'without-app', wrong)
    assert response['verified'] is False and response['unknown'] is True


def test_constructor_leaves_native_home_for_upstream_private_creation(session, tmp_path):
    run = tmp_path / 'fresh-native-home-run'
    child = ad.new_session(run, session.scope, session.task)
    home = Path(child.configuration()['home'])
    assert home.parent.is_dir() and not home.exists()
    assert not home.is_symlink()


@pytest.mark.parametrize('existing_kind', ['directory', 'file'])
def test_constructor_rejects_existing_home_without_changing_it(session, tmp_path, existing_kind):
    run = tmp_path / 'preexisting-native-home-run'
    home = run / 'home/agent-desktop'
    home.parent.mkdir(parents=True)
    if existing_kind == 'directory':
        home.mkdir()
        (home / 'old-marker.txt').write_bytes(b'preserve existing home')
    else:
        home.write_bytes(b'preserve existing home')
    with pytest.raises(ValueError, match='fresh_home_required'):
        ad.new_session(run, session.scope, session.task)
    if existing_kind == 'directory':
        assert (home / 'old-marker.txt').read_bytes() == b'preserve existing home'
    else:
        assert home.read_bytes() == b'preserve existing home'
