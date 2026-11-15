"""Offline parent-boundary checks; no native UI, model or paid calls."""
from copy import deepcopy
import json

import pytest

from agent_service import dsh_desktop as desktop, windows_task as task
from agent_service.computer import ComputerError


WINDOW = {'hwnd': 100, 'pid': 200, 'created': 'synthetic',
          'image': 'C:/Windows/explorer.exe', 'class_name': 'CabinetWClass',
          'title': 'private title', 'profile': 'explorer'}
INSTRUCTION = 'Select Documents then expand Documents'


class Backend:
    def __init__(self):
        self.observations = 0
        self.actions = []
        self.unknown = False
        self.state = {'window': deepcopy(WINDOW), 'application': 'explorer',
            'scope': 'visible_controls', 'truncated': False, 'dialogs': [],
            'controls': [{'id': 'documents', 'type': 'TreeItem', 'name': 'Documents',
                'automation_id': '', 'patterns': ['select', 'expand', 'collapse', 'focus'],
                'enabled': True, 'visible': True, 'selected': False, 'expanded': 0, 'focused': False}]}

    def observe(self, window, *, stop):
        self.observations += 1
        return deepcopy(self.state)

    def candidates(self, observation, condition):
        control = task.locate(observation, condition['selector'])
        action = {'selected': 'select', 'expanded': 'expand', 'collapsed': 'collapse'}[condition['state']]
        return [] if control is None else [{'control_id': control['id'], 'action': action, 'value': ''}]

    def act(self, window, control, action, value, before, operation, *, stop):
        self.actions.append(action)
        if self.unknown:
            return {'ok': False, 'state': 'unknown', 'effects': 'unknown'}
        key = 'selected' if action == 'select' else 'expanded'
        self.state['controls'][0][key] = action != 'collapse'
        return {'ok': True, 'state': 'verified', 'effects': 'verified'}


@pytest.fixture(autouse=True)
def no_global_discovery(monkeypatch):
    from agent_service import windows_visual_memory
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])


def scope(states=None):
    return {'schema': 1, 'instruction': INSTRUCTION, 'windows': [deepcopy(WINDOW)],
            'states': states or ['selected', 'expanded']}


def session(tmp_path, backend=None, states=None):
    backend = backend or Backend()
    return desktop.DesktopSession(tmp_path / 'desktop', INSTRUCTION, [WINDOW], backend,
                                  scope=scope(states)), backend


def step(packet, state='selected', remaining='Expand Documents'):
    return {'observation_id': packet['observation_id'],
            'stage_instruction': 'Select Documents' if state == 'selected' else 'Expand Documents',
            'remaining_instruction': remaining,
            'conditions': [{'id': 'W1C1', 'state': state, 'value': True, 'retain': False}]}


def test_real_stages_discover_reobserve_execute_and_meter(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    assert packet['ok'] and backend.observations == 1 and not backend.actions
    result = job.desktop_step(step(packet), 'step1')
    assert result['state'] == 'verified' and backend.actions == ['select']
    assert result['metrics']['observes'] >= 3  # fresh stage plan plus original execution checks
    assert result['metrics']['model_calls'] == 0
    proof = job.inspect()
    assert proof['metrics']['calls'] == 2 and proof['metrics']['actions'] == 1
    assert proof['metrics']['automatic_goal_approvals'] == 1
    assert proof['metrics']['preauthorised_scopes'] == 1
    assert proof['metrics']['human_interventions'] == 0
    assert proof['metrics']['observe_seconds'] >= 0
    assert 'private title' not in json.dumps(packet)
    assert 'task_root' not in result and 'goal' not in result


def test_auto_bound_policy_retains_production_receipt_verifier(tmp_path):
    from agent_service.windows_access import AutoWindowsBackend
    from agent_service.windows_auto import PROVIDER_BINDING
    backend = Backend()
    backend.provider_binding = deepcopy(PROVIDER_BINDING)
    backend.allowed = AutoWindowsBackend.allowed
    backend.state['controls'][0]['bounds'] = [10, 20, 110, 40]
    job, _ = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'observe1')
    assert packet['context']['windows'][0]['candidates'][0]['states'] == ['selected', 'expanded', 'collapsed']
    result = job.desktop_step(step(packet), 'step1')
    # This fake cannot issue a production Auto route receipt; the original
    # verifier must reject it even though the fake reports verified.
    assert result['state'] == 'unknown' and backend.actions == ['select']
    assert job.inspect()['stage']['provider_binding'] == PROVIDER_BINDING


def test_completed_request_cache_is_read_only_even_after_restart(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    arguments = step(packet)
    result = job.desktop_step(arguments, 'step1')
    before = (backend.observations, list(backend.actions))
    assert job.desktop_step(arguments, 'step1') == result
    resumed = desktop.DesktopSession(job.root, INSTRUCTION, [WINDOW], backend, scope=scope())
    assert resumed.desktop_step(arguments, 'step1') == result
    assert resumed.desktop_observe({}, 'new')['code'] == 'dsh_desktop_restart_read_only'
    assert (backend.observations, backend.actions) == before
    assert resumed.inspect()['reopened_read_only'] is True


def test_same_id_different_request_is_rejected(tmp_path):
    job, _ = session(tmp_path)
    job.desktop_observe({}, 'id1')
    with pytest.raises(ComputerError, match='request_id_reused'):
        job.desktop_observe({'extra': True}, 'id1')


def test_fresh_candidate_drift_rejects_before_approval_and_action(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    backend.state['controls'][0]['selected'] = True
    result = job.desktop_step(step(packet), 'step1')
    assert result['code'] == 'dsh_desktop_stale_observation'
    assert result['effects'] == 'none' and result['reobserve_required'] is True
    assert backend.actions == [] and backend.observations == 2
    assert job.inspect()['metrics']['automatic_goal_approvals'] == 0
    fresh = job.desktop_observe({}, 'observe2')
    assert fresh['state'] == 'observed'


def test_old_packet_after_new_observation_is_rejected_without_observing(tmp_path):
    job, backend = session(tmp_path)
    first = job.desktop_observe({}, 'observe1')
    second = job.desktop_observe({}, 'observe2')
    assert first['observation_id'] != second['observation_id']
    assert job.desktop_step(step(first), 'step1')['code'] == 'dsh_desktop_stale_observation'
    assert backend.observations == 2 and not backend.actions


def test_completed_stage_cannot_reuse_old_packet_or_repeat_target(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    assert job.desktop_step(step(packet), 'step1')['ok']
    assert job.desktop_step(step(packet), 'step2')['code'] == 'dsh_desktop_stale_observation'
    current = job.desktop_observe({}, 'observe2')
    repeated = job.desktop_step(step(current), 'step3')
    assert repeated['code'] == 'windows_stages_completed_target_repeated'
    assert backend.actions == ['select']
    final = job.desktop_step(step(current, state='expanded', remaining=''), 'step4')
    assert final['state'] == 'verified' and backend.actions == ['select', 'expand']
    assert len(job.inspect()['stage']['completed_stages']) == 2


def test_unknown_sealed_and_blocks_all_new_calls_after_restart(tmp_path):
    backend = Backend()
    backend.unknown = True
    job, _ = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'observe1')
    result = job.desktop_step(step(packet), 'step1')
    assert result['state'] == 'unknown' and backend.actions == ['select']
    count = backend.observations
    assert job.desktop_observe({}, 'observe2')['state'] == 'unknown'
    resumed = desktop.DesktopSession(job.root, INSTRUCTION, [WINDOW], backend, scope=scope())
    assert resumed.desktop_step(step(packet), 'step1') == result
    assert resumed.desktop_step(step(packet), 'new')['state'] == 'unknown'
    assert resumed.inspect()['blocked'] == 'dsh_desktop_unknown_no_replay'
    assert backend.observations == count and backend.actions == ['select']


def test_pending_intent_never_replayed_or_filled_in(tmp_path):
    job, backend = session(tmp_path)
    request = {'schema': 1, 'request_id': 'lost', 'name': 'desktop_step',
               'arguments': {}, 'call_id': None}
    task._save(job.root / 'requests' / '0001.intent.json', request)
    assert job.desktop_step({}, 'lost')['state'] == 'unknown'
    assert job.desktop_observe({}, 'new')['state'] == 'unknown'
    assert not list((job.root / 'requests').glob('*.result.json'))
    assert not backend.observations and not backend.actions
    assert job.inspect()['blocked'] == 'dsh_desktop_pending_unknown'


def test_dispatch_exception_and_secret_is_sanitized_and_stops_node(tmp_path, monkeypatch):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    def fail(*args, **kwargs):
        raise RuntimeError('SECRET-token-or-password')
    monkeypatch.setattr(desktop.stages, 'execute', fail)
    payload = {'name': 'desktop_step', 'arguments': step(packet), 'request_id': 'step1', 'call_id': 'upstream1'}
    with pytest.raises(ComputerError, match='dsh_desktop_unknown_no_replay'):
        job.tool_handler(payload)
    evidence = job.inspect()
    assert evidence['requests'][-1]['result']['state'] == 'unknown'
    assert 'SECRET-token-or-password' not in json.dumps(evidence)
    with pytest.raises(ComputerError, match='dsh_desktop_unknown_no_replay'):
        job.tool_handler(payload)
    assert not backend.actions


@pytest.mark.parametrize('mutation', ['extra', 'path', 'code', 'state', 'id', 'value', 'retain', 'multiple'])
def test_strict_step_scope_rejects_without_more_observation(tmp_path, mutation):
    job, backend = session(tmp_path, states=['selected'])
    packet = job.desktop_observe({}, 'observe1')
    args = step(packet)
    if mutation in {'extra', 'path', 'code'}:
        args[mutation] = 'C:/do-not-read-or-execute'
    elif mutation == 'state':
        args['conditions'][0]['state'] = 'expanded'
    elif mutation == 'id':
        args['conditions'][0]['id'] = 'W1C999'
    elif mutation == 'value':
        args['conditions'][0]['value'] = 'true'
    elif mutation == 'retain':
        args['conditions'][0]['retain'] = 1
    elif mutation == 'multiple':
        args['conditions'].append(deepcopy(args['conditions'][0]))
    result = job.desktop_step(args, 'step1')
    assert not result['ok'] and result['effects'] == 'none'
    assert backend.observations == 1 and not backend.actions


@pytest.mark.parametrize('mutation', ['missing', 'instruction', 'windows', 'states', 'extra'])
def test_scope_must_be_explicit_exact_and_narrow(tmp_path, mutation):
    authorization = scope()
    if mutation == 'missing':
        authorization = None
    elif mutation == 'instruction':
        authorization['instruction'] = 'different'
    elif mutation == 'windows':
        authorization['windows'][0]['pid'] += 1
    elif mutation == 'states':
        authorization['states'].append('invoke')
    else:
        authorization['grant_all'] = True
    with pytest.raises(ComputerError, match='scope_invalid'):
        desktop.DesktopSession(tmp_path / 'job', INSTRUCTION, [WINDOW], Backend(), scope=authorization)
    assert not (tmp_path / 'job').exists()


def test_reopen_changed_binding_and_nonempty_directory_reject(tmp_path):
    job, backend = session(tmp_path)
    changed = scope(['selected'])
    with pytest.raises(ComputerError, match='binding_changed'):
        desktop.DesktopSession(job.root, INSTRUCTION, [WINDOW], backend, scope=changed)
    unrelated = tmp_path / 'unrelated'
    unrelated.mkdir()
    (unrelated / 'keep.txt').write_text('keep', encoding='utf-8')
    with pytest.raises(ComputerError, match='root_not_exclusive'):
        desktop.DesktopSession(unrelated, INSTRUCTION, [WINDOW], backend, scope=scope())
    assert (unrelated / 'keep.txt').read_text('utf-8') == 'keep'


def test_shared_scope_guard_denies_foreign_window_and_non_find_value():
    goal = {'schema': 1, 'instruction': 'Select Documents', 'max_steps': 12,
            'conditions': [{'id': 'target_1', 'window': deepcopy(WINDOW),
                'selector': {'type': 'TreeItem', 'name': 'Documents', 'automation_id': ''},
                'state': 'selected', 'value': True, 'retain': False}]}
    assert desktop.validate_scope_goal(scope(), goal) == goal
    goal['conditions'][0]['window']['pid'] += 1
    with pytest.raises(ComputerError, match='goal_outside_scope'):
        desktop.validate_scope_goal(scope(), goal)
    goal['conditions'][0].update(window=deepcopy(WINDOW), state='value', value='arbitrary')
    goal['conditions'][0]['selector'] = {'type': 'Edit', 'name': 'Search', 'automation_id': ''}
    with pytest.raises(ComputerError, match='goal_outside_scope'):
        desktop.validate_scope_goal(scope(['value']), goal)


@pytest.mark.parametrize('text,allowed', [('预算', True), ('', True), ('unrequested', False)])
def test_shared_find_scope_only_allows_original_literal(text, allowed):
    window = {**WINDOW, 'image': 'C:/WPS/wps.exe', 'class_name': 'OpusApp', 'profile': 'observe_only'}
    authorization = {'schema': 1, 'instruction': '查找预算', 'windows': [window], 'states': ['value']}
    goal = {'schema': 1, 'instruction': '当前查找阶段', 'max_steps': 12,
            'conditions': [{'id': 'target_1', 'window': window,
                'selector': {'type': 'ComboBox', 'name': '查找内容(N)', 'automation_id': ''},
                'state': 'value', 'value': text, 'retain': False}]}
    if allowed:
        assert desktop.validate_scope_goal(authorization, goal) == goal
    else:
        with pytest.raises(ComputerError, match='goal_outside_scope'):
            desktop.validate_scope_goal(authorization, goal)


@pytest.mark.parametrize('label,allowed', [('区分大小写(H)', True), ('Other setting', False)])
def test_shared_checkbox_scope_only_allows_existing_find_options(label, allowed):
    window = {**WINDOW, 'image': 'C:/WPS/wps.exe', 'class_name': 'OpusApp', 'profile': 'observe_only'}
    authorization = {'schema': 1, 'instruction': '区分大小写', 'windows': [window], 'states': ['checked']}
    goal = {'schema': 1, 'instruction': '当前阶段', 'max_steps': 12,
            'conditions': [{'id': 'target_1', 'window': window,
                'selector': {'type': 'CheckBox', 'name': label, 'automation_id': ''},
                'state': 'checked', 'value': True, 'retain': False}]}
    if allowed:
        assert desktop.validate_scope_goal(authorization, goal) == goal
    else:
        with pytest.raises(ComputerError, match='goal_outside_scope'):
            desktop.validate_scope_goal(authorization, goal)


PROTECTED = {'owner_hwnd': 40266486, 'owner_pid': 30708}


def protected_scope(windows=None):
    result = scope()
    if windows is not None:
        result['windows'] = deepcopy(windows)
    result['blocked_resources'] = [deepcopy(PROTECTED)]
    return result


def with_shared_find(observation, *, include_identity=True):
    result = deepcopy(observation)
    result['controls'][0].update(owner_hwnd=PROTECTED['owner_hwnd'],
                                 runtime_id=[42, PROTECTED['owner_hwnd'], 4, -2147483306])
    if include_identity:
        result['dialogs'] = [{'hwnd': PROTECTED['owner_hwnd'], 'pid': PROTECTED['owner_pid'],
                              'created': 'original-find-process', 'dialog_kind': 'find'}]
    return result


def test_shared_owner_blocked_under_new_top_window_before_context_or_action(tmp_path):
    new_window = {**WINDOW, 'hwnd': 7013924, 'pid': 19076}
    backend = Backend()
    backend.state['window'] = new_window
    backend.state = with_shared_find(backend.state)
    job = desktop.DesktopSession(tmp_path / 'new-job', INSTRUCTION, [new_window], backend,
                                  scope=protected_scope([new_window]))
    result = job.desktop_observe({}, 'observe1')
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert result['code'] == 'dsh_desktop_protected_resource'
    assert backend.observations == 1 and not backend.actions
    assert job._stage_root() is None
    assert job.inspect()['blocked'] is None


def test_protected_owner_missing_pid_is_conservatively_blocked():
    backend = Backend()
    for observation in [with_shared_find(backend.state, include_identity=False),
                        {'office_find': {'dialog': {'hwnd': PROTECTED['owner_hwnd']}}}]:
        with pytest.raises(ComputerError, match='protected_resource'):
            desktop.validate_resource_access(protected_scope(), observation)


def test_nested_office_find_owner_pid_not_selected_window_pid():
    observation = {'window': {**WINDOW, 'hwnd': 7013924, 'pid': 19076},
                   'office_find': {'dialog': {'hwnd': 40266486, 'pid': 30708,
                                              'created': 'original-find-process'}}}
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(protected_scope(), observation)
    other = deepcopy(observation)
    other['office_find']['dialog']['pid'] = 99999
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(protected_scope(), other)


def test_optional_creation_identity_cannot_relabel_same_process_resource():
    authorization = protected_scope()
    authorization['blocked_resources'][0]['owner_created'] = 'original-find-process'
    original = {'dialog': {'hwnd': 40266486, 'pid': 30708, 'created': 'original-find-process'}}
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(authorization, original)
    missing_created = {'dialog': {'hwnd': 40266486, 'pid': 30708}}
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(authorization, missing_created)
    changed_created = {'dialog': {'hwnd': 40266486, 'pid': 30708, 'created': 'changed-process'}}
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(authorization, changed_created)


def test_runtime_id_owner_without_explicit_owner_field_is_blocked():
    observation = {'controls': [{'runtime_id': [42, 40266486, 4, -2147483306]}]}
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.validate_resource_access(protected_scope(), observation)


@pytest.mark.parametrize('method', ['observe', 'observe_target', 'observe_condition', 'office_snapshot'])
def test_shared_guard_wraps_all_existing_observation_entry_points(method):
    class AllReadBackend:
        def __init__(self):
            self.reads = 0
        def read(self, *args, **kwargs):
            self.reads += 1
            return with_shared_find(Backend().state)
        observe = observe_target = observe_condition = office_snapshot = read
    backend = AllReadBackend()
    guarded = desktop.guard_backend(backend, protected_scope())
    with pytest.raises(ComputerError, match='protected_resource'):
        getattr(guarded, method)(WINDOW, stop=lambda: False)
    assert backend.reads == 1


def test_shared_guard_rejects_candidates_and_direct_act_without_delegating(tmp_path):
    backend = Backend()
    guarded = desktop.guard_backend(backend, protected_scope())
    observation = with_shared_find(backend.state)
    condition = {'window': WINDOW, 'selector': {}, 'state': 'selected'}
    with pytest.raises(ComputerError, match='protected_resource'):
        guarded.candidates(observation, condition)
    with pytest.raises(ComputerError, match='protected_resource'):
        guarded.act(WINDOW, observation['controls'][0], 'select', '', 'before', tmp_path,
                    stop=lambda: False)
    assert not backend.actions


def test_resource_first_seen_at_execute_observation_is_none_not_unknown(tmp_path):
    class LaterProtectedBackend(Backend):
        def observe(self, window, *, stop):
            observed = super().observe(window, stop=stop)
            return with_shared_find(observed) if self.observations >= 3 else observed
    backend = LaterProtectedBackend()
    job = desktop.DesktopSession(tmp_path / 'job', INSTRUCTION, [WINDOW], backend,
                                  scope=protected_scope())
    packet = job.desktop_observe({}, 'observe1')
    assert packet['state'] == 'observed'
    result = job.desktop_step(step(packet), 'step1')
    assert result['code'] == 'dsh_desktop_protected_resource'
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert backend.observations == 3 and not backend.actions
    evidence = job.inspect()
    assert evidence['blocked'] is None and evidence['metrics']['actions'] == 0
    assert evidence['stage']['summary']['state'] == 'failed'
    assert evidence['stage']['summary']['resumable'] is True  # original task contract, not trial authority


def test_shared_baseline_guard_blocks_before_original_stage_or_model(tmp_path):
    backend = Backend()
    backend.state = with_shared_find(backend.state)
    class NoModel:
        calls = 0
        def complete(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError('model must not be called')
    model = NoModel()
    with pytest.raises(ComputerError, match='protected_resource'):
        desktop.stages.create_and_advance(INSTRUCTION, [WINDOW],
            desktop.guard_backend(backend, protected_scope()), model, parent=tmp_path / 'stages')
    assert model.calls == 0 and not backend.actions
    assert not (tmp_path / 'stages').exists()


@pytest.mark.parametrize('resource', [
    {'owner_hwnd': 1}, {'owner_hwnd': 1, 'owner_pid': 0},
    {'owner_hwnd': True, 'owner_pid': 2}, {'owner_hwnd': 1, 'owner_pid': 2, 'runtime_id': []},
    {'owner_hwnd': 1, 'owner_pid': 2, 'owner_created': ''},
])
def test_malformed_blocked_resource_scope_is_rejected_before_root_creation(tmp_path, resource):
    authorization = protected_scope()
    authorization['blocked_resources'] = [resource]
    with pytest.raises(ComputerError, match='scope_invalid'):
        desktop.DesktopSession(tmp_path / 'job', INSTRUCTION, [WINDOW], Backend(), scope=authorization)
    assert not (tmp_path / 'job').exists()


@pytest.mark.parametrize('metered', [False, True])
def test_original_information_task_context_reaches_bound_backend_and_completes(tmp_path, monkeypatch, metered):
    # Reuse the established native-information fixture, not a setter-only
    # stand-in: original stages/task set the context and the real Auto bound
    # methods use it to inspect prior open/capture/close phase evidence.
    from test_office_information import prepare
    root, preview, underlying, actions, _ = prepare(tmp_path, monkeypatch)
    wrapped = desktop.guard_backend(underlying, {'blocked_resources': []})
    if metered:
        wrapped = desktop._Meter(wrapped)
    assert not hasattr(underlying, 'information_task_root')
    result = desktop.stages.execute(root, wrapped)
    assert result['summary']['state'] == 'verified'
    assert result['required_information_verified'] is True
    assert result['information_results'][0]['value']['statistics']['words'] == 21
    assert actions == ['open', 'capture', 'close']
    assert str(underlying.information_task_root) == str(preview['task_root'])
    assert wrapped.information_task_root == underlying.information_task_root
    assert 'information_task_root' not in wrapped.__dict__


@pytest.mark.parametrize('value', ['selected', 1, False, None])
def test_bad_typed_value_returns_fixed_hint_and_preserves_arguments(tmp_path, value):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    args = step(packet)
    args['conditions'][0]['value'] = value
    unchanged = deepcopy(args)
    result = job.desktop_step(args, 'bad1')
    assert result['code'] == 'dsh_desktop_condition_value_invalid'
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert result['schema_hint'] == desktop.VALUE_CONTRACT
    assert backend.observations == 1 and not backend.actions
    assert args == unchanged
    assert job.inspect()['stage']['stage_number'] == 0
    assert job.desktop_observe({}, 'observe2')['state'] == 'observed'


def test_real_dsh_adapter_corrects_bad_information_value_then_original_lifecycle(tmp_path, monkeypatch):
    from test_office_information import fixture_candidate, native_fixture, Backend as InformationBackend, WINDOW as INFO_WINDOW
    from agent_service import dsh_runtime, openai_profile
    from agent_service.dsh_model import DSHModel
    candidate, proof = fixture_candidate(tmp_path)
    actions, _ = native_fixture(monkeypatch, proof)
    backend = InformationBackend(tmp_path / 'native', candidate)
    instruction = '读取字数和页数并关闭统计面板'
    authorization = {'schema': 1, 'instruction': instruction, 'windows': [INFO_WINDOW], 'states': ['information']}
    job = desktop.DesktopSession(tmp_path / 'desktop', instruction, [INFO_WINDOW], backend,
                                  scope=authorization)

    class OfflineCloud:
        def __init__(self):
            self.calls, self.last_call, self.original_bad_args = [], None, None

        def complete(self, system, user, *, max_tokens):
            body = json.loads(user)
            self.calls.append(body)
            number = len(self.calls)
            assert max_tokens == 1024
            self.last_call = {'state': 'settled', 'provider': 'openai', 'model': openai_profile.MODEL,
                'returned_model': openai_profile.MODEL, 'reservation_id': f'offline-information-{number}',
                'charged_micro': 180, 'usage': {'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13}}
            if number in {1, 3}:
                if number == 3:
                    block = body['messages'][-1]['content'][0]
                    feedback = block['value'] if block['type'] == 'json' else json.loads(block['text'])
                    assert feedback['code'] == 'dsh_desktop_condition_value_invalid'
                    assert feedback['effects'] == 'none' and feedback['schema_hint'] == desktop.VALUE_CONTRACT
                    assert not actions and job.inspect()['metrics']['actions'] == 0
                return {'type': 'tool_call', 'id': f'observe-{number}', 'name': 'desktop_observe', 'arguments': {}}
            block = body['messages'][-1]['content'][0]
            previous = block['value'] if block['type'] == 'json' else json.loads(block['text'])
            if number in {2, 4}:
                assert previous['state'] == 'observed'
                row = previous['context']['windows'][0]['candidates'][0]
                assert row['capability_id'] == 'word.statistics'
                args = {'observation_id': previous['observation_id'], 'stage_instruction': instruction,
                    'remaining_instruction': '', 'conditions': [{'id': row['id'], 'state': 'information',
                        'value': '字数和页数' if number == 2 else True, 'retain': False}]}
                if number == 2:
                    self.original_bad_args = deepcopy(args)
                    assert not actions
                return {'type': 'tool_call', 'id': f'information-{number}', 'name': 'desktop_step', 'arguments': args}
            assert number == 5 and previous['state'] == 'verified'
            assert previous['information_results'][0]['value']['statistics']['words'] == 21
            assert actions == ['open', 'capture', 'close']
            return {'type': 'text', 'text': '已读取实际统计并关闭原面板。'}

    cloud = OfflineCloud()
    model = DSHModel(tmp_path / 'model', cloud)
    result = dsh_runtime.DSHProcess(dsh_runtime.runtime_spec()).run({
        'task': instruction, 'system': desktop.VALUE_CONTRACT, 'model': openai_profile.MODEL,
        'max_steps': 8, 'tool_specs': desktop.TOOL_SPECS}, model.complete, job.tool_handler,
        timeout_seconds=45)
    assert result['status'] == 'completed'
    assert result['model_calls'] == 5 and result['tool_calls'] == 4
    evidence = job.inspect()
    assert evidence['stage']['required_information_verified'] is True
    assert evidence['metrics']['actions'] == 3
    assert evidence['requests'][1]['request']['arguments'] == cloud.original_bad_args
    assert evidence['requests'][1]['result']['metrics']['act_calls'] == 0
    assert evidence['requests'][1]['result']['metrics']['observes'] == 0
    assert all(json.loads(path.read_text('utf-8'))['proof_kind'] == 'test_double'
               for path in (tmp_path / 'model').glob('call-*/result.json'))
