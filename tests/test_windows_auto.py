"""Automatic route selection and durable binding; no live UI or providers."""
from copy import deepcopy

import pytest

from agent_service import windows_access as access, windows_auto as auto, windows_task as task
from agent_service import windows_winapp as winapp, windows_mcp as mcp
from agent_service.computer import ComputerError, digest, read_record, write_new
from test_windows_task import WINDOW, goal
from test_windows_mcp_backend import native


def fixture(kind='TreeItem', action='select', state='selected', value=True, **changes):
    control = dict(id='target', runtime_id=[1, 2], type=kind, name='View', automation_id='target',
        patterns=[action], enabled=True, visible=True, selected=False, checked=0,
        expanded=0, value='', bounds=[10, 10, 30, 30], ancestors=[])
    control.update(changes)
    observed = dict(window=deepcopy(WINDOW), application='explorer', controls=[control],
                    truncated=False, dialogs=[])
    condition = dict(id='target', window=deepcopy(WINDOW),
        selector={k: control[k] for k in ('type', 'name', 'automation_id')},
        state=state, value=value, retain=True)
    return observed, condition, control


@pytest.mark.parametrize('kind,action,state,value,provider,route', [
    ('CheckBox', 'toggle', 'checked', 1, mcp.PROVIDER_BINDING, 'windows-mcp-guarded-click-v1'),
    ('RadioButton', 'select', 'selected', True, mcp.PROVIDER_BINDING, 'windows-mcp-guarded-click-v1'),
    ('TabItem', 'select', 'selected', True, mcp.PROVIDER_BINDING, 'windows-mcp-guarded-click-v1'),
    ('TreeItem', 'select', 'selected', True, winapp.PROVIDER_BINDING, 'winapp-explicit-invoke'),
    ('ListItem', 'select', 'selected', True, winapp.PROVIDER_BINDING, 'winapp-explicit-invoke'),
    ('TreeItem', 'expand', 'expanded', 1, winapp.PROVIDER_BINDING, 'winapp-explicit-invoke'),
    ('TreeItem', 'collapse', 'collapsed', 0, winapp.PROVIDER_BINDING, 'winapp-explicit-invoke'),
    ('Edit', 'set_value', 'value', 'needle', None, 'native-ValuePattern'),
    ('ComboBox', 'set_value', 'value', 'needle', None, 'native-ValuePattern'),
])
def test_deterministic_routes_and_intent_precedes_worker(tmp_path, monkeypatch, kind, action, state, value, provider, route):
    observed, condition, control = fixture(kind, action, state, value,
        name='Search option' if action == 'set_value' else 'View', expanded=1 if action == 'collapse' else 0)
    backend = access.AutoWindowsBackend(tmp_path)
    candidates = backend.candidates(observed, condition)
    assert len(candidates) == 1
    root = tmp_path / 'operation'
    calls = []
    def worker(request, **kwargs):
        proof = auto.verify_request(request, root)
        assert proof['selected'] == {'provider': provider, 'route': route}
        assert kwargs['root'] == root
        calls.append(request)
        return {'ok': False, 'state': 'unknown', 'effects': 'unknown'}
    monkeypatch.setattr(backend, '_call', worker)
    argument = candidates[0]['value']
    result = backend.act(WINDOW, control, action, argument, digest(observed), root)
    assert result['state'] == 'unknown' and len(calls) == 1
    assert calls[0].get('provider') == provider
    with pytest.raises(ComputerError, match='windows_auto_route_missing'):
        backend.act(WINDOW, control, action, argument, digest(observed), tmp_path / 'retry')
    assert len(calls) == 1


@pytest.mark.parametrize('kind,action,state,value,changes', [
    ('Button', 'invoke', 'selected', True, {}),
    ('Edit', 'Type', 'value', 'needle', {'name': 'Search'}),
    ('CheckBox', 'toggle', 'checked', 1, {'name': 'Delete account'}),
    ('TabItem', 'select', 'selected', True, {'bounds': None}),
    ('TreeItem', 'expand', 'expanded', 1, {'expanded': None}),
    ('Edit', 'set_value', 'value', 'needle', {'name': 'Password'}),
])
def test_unsupported_target_stops_without_dispatch(tmp_path, kind, action, state, value, changes):
    obs, condition, control = fixture(kind, action, state, value, **changes)
    backend = access.AutoWindowsBackend(tmp_path)
    assert backend.candidates(obs, condition) == []
    assert auto.route(obs, control, action, value, condition['selector']) is None


def prepared(tmp_path, monkeypatch):
    obs, condition, control = fixture()
    backend = access.AutoWindowsBackend(tmp_path)
    backend.candidates(obs, condition)
    root = tmp_path / 'operation'
    seen = []
    monkeypatch.setattr(backend, '_call', lambda request, **kwargs: seen.append(request) or {'ok': False})
    backend.act(WINDOW, control, 'select', '', digest(obs), root)
    return root, seen[0], obs, condition, control


@pytest.mark.parametrize('field,value', [('provider', mcp.PROVIDER_BINDING), ('action', 'toggle'),
    ('value', '1'), ('before_sha', 'wrong'), ('auto_route_sha256', 'wrong'),
    ('document_token', 'invented'), ('unexpected', True)])
def test_worker_rejects_changed_route_or_request(tmp_path, monkeypatch, field, value):
    root, request, *_ = prepared(tmp_path, monkeypatch)
    request[field] = value
    with pytest.raises(ComputerError, match='windows_auto_route_invalid'):
        auto.verify_request(request, root)


def test_recovery_keeps_exact_component_binding_and_old_tasks(tmp_path):
    backend = access.AutoWindowsBackend(tmp_path)
    bound = task.create(tmp_path, goal(), provider_binding=auto.PROVIDER_BINDING)
    assert task.load(bound)['provider_binding'] == auto.PROVIDER_BINDING
    assert type(access.backend_for_task(bound)) is access.AutoWindowsBackend
    assert access.backend_for_binding(auto.PROVIDER_BINDING, fallback=backend) is backend
    assert backend.allow_visual_options is False and backend.allow_office_options is True
    old = task.create(tmp_path, goal())
    assert type(access.backend_for_task(old)) is access.WindowsBackend
    assert type(access.backend_for_binding(mcp.PROVIDER_BINDING)) is access.WindowsMcpBackend
    invalid = deepcopy(auto.PROVIDER_BINDING)
    invalid['components']['winapp']['version'] = 'future'
    assert not winapp.valid_provider_binding(invalid)
    with pytest.raises(ComputerError, match='windows_provider_binding_invalid'):
        access.backend_for_binding(invalid)


def test_no_success_from_wrapper_without_worker_receipts(tmp_path, monkeypatch):
    root, request, observed, condition, _ = prepared(tmp_path, monkeypatch)
    candidate = {'control_id': 'target', 'action': 'select', 'value': ''}
    write_new(root / 'native-request.json', request)
    result = {'ok': True, 'state': 'verified', 'effects': 'verified'}
    with pytest.raises(ComputerError):
        auto.verify_result(root, condition, candidate, digest(observed), result)
    write_new(root / 'native-outcome.json', {**result, 'input_epoch': 33})
    write_new(root / 'native-intent.json', {'request_sha': digest(request)})
    auto.verify_result(root, condition, candidate, digest(observed), result)


def after_run(tmp_path, monkeypatch, *, change=None, include_after=True, effects='verified',
              final_change=False, null_after=False, stop_after_effect=False):
    """Use the real auto policy and receipts, replacing only OS interaction."""
    observed, condition, control = fixture()
    observed['scope'] = 'visible_controls'
    backend = access.AutoWindowsBackend(tmp_path / 'native')
    reads = []
    acts = []
    halted = [False]
    monkeypatch.setattr(backend, 'begin_run', lambda: None)

    def observe_condition(given, *, stop):
        reads.append(deepcopy(given))
        if final_change and len(reads) == 3:
            control['selected'] = False
        return deepcopy(observed)

    def worker(request, *, root, stop):
        acts.append(deepcopy(request))
        auto.verify_request(request, root)
        control['selected'] = True
        after = deepcopy(observed)
        if change:
            change(after)
        result = dict(ok=effects != 'unknown', state='unknown' if effects == 'unknown' else 'verified',
                      effects=effects)
        if include_after:
            result['observation'] = None if null_after else after
        write_new(root / 'native-request.json', request)
        write_new(root / 'native-intent.json', {'request_sha': digest(request)})
        write_new(root / 'native-outcome.json', result)
        halted[0] = stop_after_effect
        return result

    monkeypatch.setattr(backend, 'observe_condition', observe_condition)
    monkeypatch.setattr(backend, '_call', worker)
    root = task.create(tmp_path / 'tasks', goal(condition), provider_binding=auto.PROVIDER_BINDING)
    result = task.run(root, backend, stop=lambda: halted[0])
    outcome = task._load(root / 'attempts' / '0001' / 'outcome.json')[0]
    return root, backend, result, outcome, reads, acts


def test_proven_after_is_consumed_once_and_final_observation_is_fresh(tmp_path, monkeypatch):
    root, backend, result, outcome, reads, acts = after_run(tmp_path, monkeypatch)
    assert result['ok'] and len(reads) == 3 and len(acts) == 1
    assert outcome['backend_calls']['observe']['calls'] == 3
    assert outcome['postcondition_reuse']['reuses'] == 1
    assert outcome['postcondition_reuse']['validation_seconds'] >= 0
    before = len(reads), len(acts)
    assert task.run(root, backend)['ok']
    # Another run freshly rechecks retained/final state; it cannot reuse the
    # prior run's snapshot or repeat its action.
    assert (len(reads), len(acts)) == (before[0] + 2, before[1])
    second = task._load(root / 'attempts' / '0002' / 'outcome.json')[0]
    assert second['postcondition_reuse']['reuses'] == 0


def test_final_fresh_read_detects_mutation_after_reused_completion(tmp_path, monkeypatch):
    _, _, result, outcome, reads, acts = after_run(tmp_path, monkeypatch, final_change=True)
    assert result['state'] == 'failed' and result['code'] == 'windows_final_state_changed'
    assert len(reads) == 3 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 1


@pytest.mark.parametrize('effects', ['verified', 'observed'])
def test_legacy_missing_after_or_observed_effect_uses_fresh_read(tmp_path, monkeypatch, effects):
    _, _, result, outcome, reads, acts = after_run(
        tmp_path, monkeypatch, include_after=effects != 'verified', effects=effects)
    assert result['ok'] and len(reads) == 4 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 0


@pytest.mark.parametrize('change', [
    lambda o: o['window'].update(pid=999),
    lambda o: o.update(truncated=True),
    lambda o: o.update(dialogs=[{'hwnd': 300}]),
    lambda o: o.update(scope='another_scope'),
    lambda o: o.update(blocked_reason='owned_window_requires_manual_attention',
                       blocked_windows=[{'hwnd': 300, 'class_name': '#32770'}]),
    lambda o: o['controls'].append(deepcopy(o['controls'][0])),
    lambda o: o['controls'][0].update(selected=False),
    lambda o: o.update(application='another_app'),
])
def test_proven_invalid_after_fails_unknown_without_fallback_or_replay(tmp_path, monkeypatch, change):
    root, backend, result, outcome, reads, acts = after_run(tmp_path, monkeypatch, change=change)
    assert result['state'] == 'unknown' and len(reads) == 2 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 0
    with pytest.raises(ComputerError, match='windows_unknown_requires_review'):
        task.run(root, backend)
    assert len(reads) == 2 and len(acts) == 1


@pytest.mark.parametrize('effects', ['none', 'unknown'])
def test_none_or_unknown_effect_never_reuses_after(tmp_path, monkeypatch, effects):
    _, _, result, outcome, reads, acts = after_run(tmp_path, monkeypatch, effects=effects)
    assert result['state'] == 'unknown' and len(reads) == 2 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 0


def test_explicit_null_after_is_not_a_legacy_missing_observation(tmp_path, monkeypatch):
    _, _, result, outcome, reads, acts = after_run(tmp_path, monkeypatch, null_after=True)
    assert result['state'] == 'unknown' and len(reads) == 2 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 0


def test_cancelled_before_consumption_does_not_count_a_reuse(tmp_path, monkeypatch):
    _, _, result, outcome, reads, acts = after_run(tmp_path, monkeypatch, stop_after_effect=True)
    assert result['state'] == 'unknown' and len(reads) == 2 and len(acts) == 1
    assert outcome['postcondition_reuse']['reuses'] == 0


def test_unknown_task_never_replays_or_switches_provider(tmp_path):
    from test_windows_task import Backend
    bound = task.create(tmp_path, goal(), provider_binding=auto.PROVIDER_BINDING)
    backend = Backend()
    backend.provider_binding = auto.PROVIDER_BINDING
    backend.result = {'ok': False, 'state': 'unknown', 'effects': 'unknown'}
    first = task.run(bound, backend)
    assert first['state'] == 'unknown' and len(backend.calls) == 1
    with pytest.raises(ComputerError, match='windows_unknown_requires_review'):
        task.run(bound, backend)
    assert len(backend.calls) == 1


def test_office_auto_keeps_source_snapshot_concrete_binding_and_stage_gate(tmp_path):
    from test_windows_winapp_office import source_snapshot
    from agent_service import windows_winapp_office as office
    snapshot = source_snapshot(tmp_path)
    item = office.candidates_for(snapshot)[0]
    condition = office.condition(item)
    spec = {'schema': 1, 'instruction': 'close', 'conditions': [condition], 'max_steps': 1}
    with pytest.raises(ComputerError, match='windows_office_stage_required'):
        task.create(tmp_path, spec, provider_binding=auto.PROVIDER_BINDING)
    child = task.create(tmp_path, spec, provider_binding=auto.PROVIDER_BINDING,
        stage_binding={'root': str(tmp_path / 'stages'), 'number': 1})
    assert task.load(child)['provider_binding'] == auto.PROVIDER_BINDING
    assert read_record(tmp_path / 'worker' / 'native-request.json')['provider'] == winapp.OFFICE_PROVIDER_BINDING


def test_auto_selected_mcp_enters_existing_guarded_worker_and_readback(native, tmp_path):
    observed, control = native.obs, native.c
    condition = dict(id='target', window=observed['window'],
        selector={k: control[k] for k in ('type', 'name', 'automation_id')},
        state='selected', value=True, retain=True)
    proof = {'schema': 1, 'policy_binding': deepcopy(auto.PROVIDER_BINDING), 'condition': condition,
             'observation': deepcopy(observed), 'selected': auto.route(observed, control, 'select', '')}
    write_new(tmp_path / 'auto-route.json', proof)
    native.request.update(selector=condition['selector'], auto_route_sha256=digest(proof))
    result = access._perform(native.request, tmp_path, lambda: None, [1])
    assert result['ok'] and result['state'] == 'verified'
    assert native.calls.count('dispatch') == 1
    assert read_record(tmp_path / 'native-intent.json')['request_sha'] == digest(native.request)


def test_native_value_route_preserves_same_find_observation_mode(tmp_path, monkeypatch):
    root, request, *_ = prepared(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(access, '_observe', lambda *args, **kwargs: calls.append(kwargs) or ({}, {}))
    request.pop('provider')
    access._request_observation(request, lambda: None)
    assert calls == [{'winapp_find': True}]
