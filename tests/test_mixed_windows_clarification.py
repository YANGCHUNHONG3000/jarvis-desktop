"""Windows clarification evidence and original-window recovery, entirely offline."""
from copy import deepcopy
import json

import pytest

from agent_service import mixed_tasks as mixed, windows_access, windows_auto, windows_intent
from agent_service.computer import ComputerError, digest
from test_mixed_tasks import Client, STEPS, WINDOW, setup
from test_mixed_clarification import rewrite, snapshot
from test_windows_task import Backend, control


class ObservedBackend(Backend):
    provider_binding = deepcopy(windows_auto.PROVIDER_BINDING)
    allowed = staticmethod(windows_access.AutoWindowsBackend.allowed)
    attention = None
    observation_change = None
    observe_error = None

    def observe(self, window, *, stop):
        if self.observe_error:
            raise self.observe_error
        raw = {**super().observe(window, stop=stop), 'scope': 'visible_controls',
               'application': 'explorer', 'dialogs': []}
        if self.attention:
            raw.update(controls=[], blocked_reason=self.attention,
                       blocked_windows=[{'hwnd': 500, 'class_name': '#32770'}])
        if self.observation_change:
            self.observation_change(raw)
        return raw


class GoalClient:
    def __init__(self, response=None, error=None, target='Documents'):
        self.response, self.error, self.target = response, error, target
        self.calls = []

    def complete(self, system, context, **kwargs):
        self.calls.append((system, context, kwargs))
        if self.error:
            raise self.error
        if self.response is not None:
            return deepcopy(self.response)
        rows = json.loads(context)['windows'][0]['candidates']
        row = next(row for row in rows if row['label'] == self.target)
        return {'conditions': [{'id': row['id'], 'state': 'selected', 'value': True, 'retain': True}]}


@pytest.fixture
def ready_windows(setup, monkeypatch):
    root, records = setup
    backend = ObservedBackend(control(bounds=[10, 10, 90, 30]))
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    monkeypatch.setattr(windows_access, 'backend_for_binding', lambda _: backend)
    monkeypatch.setattr(windows_auto, 'verify_result', lambda *args: None)
    split = mixed.split(root, Client())
    mixed.approve(root, split['plan_sha256'])
    return root, records, backend


def reject(ready_windows):
    root, _, backend = ready_windows
    client = GoalClient({'conditions': []})
    result = mixed.prepare(root, client)
    assert result['state'] == 'clarification' and len(client.calls) == 1
    assert backend.calls == []
    return result, client


def test_explicit_rejection_is_recorded_before_goal_error_and_answer_is_local(ready_windows):
    root, records, backend = ready_windows
    view, client = reject(ready_windows)
    record = root/'windows-planning'/'step-0'
    assert mixed._load(record/'response.json') == {'conditions': []}
    request = mixed._load(record/'request.json')
    assert request['system_sha256'] == digest(windows_intent.SYSTEM)
    assert request['observations_sha256'] == digest(mixed._load(record/'observations.json'))
    assert request['provider_binding'] == windows_auto.PROVIDER_BINDING
    assert request['context'] == client.calls[0][1]
    assert WINDOW['title'] not in request['context']
    assert not (record/'child-intent.json').exists()
    assert not (root.parent.parent/'data'/'windows_tasks').exists()
    old = snapshot(root)
    result = mixed.answer(root, 'Use the Documents tree item on the left.')
    assert result['state'] == 'ready' and result['records'] == records
    assert result['current_step']['instruction'] == view['current_step']['instruction'] + ' 补充说明：Use the Documents tree item on the left.'
    assert result['current_step']['window_ids'] == ['w1'] and result['current_step']['source_ids'] == []
    assert backend.observations == 1 and len(client.calls) == 1
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert mixed.inspect(root) == result


def test_answer_then_restart_reobserves_current_candidates_and_needs_new_approval(ready_windows):
    root, _, backend = ready_windows
    reject(ready_windows)
    mixed.answer(root, 'Select the newly visible Photos instead.')
    old = snapshot(root)
    backend.controls = [control('Photos', bounds=[15, 15, 100, 35])]
    client = GoalClient(target='Photos')
    result = mixed.prepare(root, client)
    assert result['state'] == 'preview' and backend.observations == 2
    assert result['current']['plan']['conditions'][0]['selector']['name'] == 'Photos'
    assert result['current']['windows_planning_record'] == str(root/'windows-planning'/'step-0-revision-1')
    assert [row['label'] for row in json.loads(client.calls[0][1])['windows'][0]['candidates']] == ['Photos']
    with pytest.raises(ComputerError, match='approval_required'):
        mixed.execute(root, 'f'*64)
    assert backend.calls == [] and mixed.inspect(root) == result
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert mixed.prepare(root, client) == result and len(client.calls) == 1
    done = mixed.execute(root, result['current']['plan_sha256'])
    assert done['current_index'] == 1 and len(backend.calls) == 1


@pytest.mark.parametrize('response', [{}, {'conditions': None}, {'conditions': [], 'reason': 'x'},
                                    {'conditions': [None]}, {'conditions': 'none'}, {'clarify': 'Which?'}])
def test_malformed_or_nonexplicit_response_stays_pending_without_retry(ready_windows, response):
    root, _, backend = ready_windows
    client = GoalClient(response)
    with pytest.raises(ComputerError):
        mixed.prepare(root, client)
    assert mixed._load(root/'windows-planning'/'step-0'/'response.json') == response
    assert mixed.inspect(root)['state'] == 'planning_pending'
    old = snapshot(root)
    for operation in [lambda: mixed.answer(root, 'Documents'), lambda: mixed.prepare(root, client),
                      lambda: mixed.recover_observation(root), lambda: mixed.revise_windows(root, 'Documents', ['w1'])]:
        with pytest.raises(ComputerError):
            operation()
    assert len(client.calls) == 1 and backend.calls == [] and snapshot(root) == old


def test_lost_model_response_and_historical_unrecorded_rejection_never_retry(ready_windows):
    root, _, backend = ready_windows
    client = GoalClient(error=RuntimeError('response lost'))
    with pytest.raises(RuntimeError):
        mixed.prepare(root, client)
    assert (root/'windows-planning'/'step-0'/'request.json').exists()
    assert not (root/'windows-planning'/'step-0'/'response.json').exists()
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError):
        mixed.answer(root, 'Documents')
    with pytest.raises(ComputerError):
        mixed.prepare(root, client)
    assert len(client.calls) == 1 and backend.calls == []


@pytest.mark.parametrize('target', ['observations', 'context', 'system', 'binding', 'request_windows',
                                  'raw_response', 'outcome', 'parent_response', 'child_intent', 'dispatch'])
def test_tampered_rejection_cannot_authorize_an_answer(ready_windows, target):
    root, _, _ = ready_windows
    reject(ready_windows)
    record = root/'windows-planning'/'step-0'
    if target == 'observations':
        value = mixed._load(record/'observations.json')
        value[0]['controls'][0]['name'] = 'Pictures'
        rewrite(record/'observations.json', value)
    elif target in {'context', 'system', 'binding', 'request_windows'}:
        value = mixed._load(record/'request.json')
        key = {'context': 'context', 'system': 'system_sha256', 'binding': 'provider_binding',
               'request_windows': 'windows'}[target]
        value[key] = 'changed'
        rewrite(record/'request.json', value)
    elif target in {'raw_response', 'outcome', 'parent_response'}:
        path = {'raw_response': record/'response.json', 'outcome': record/'outcome.json',
                'parent_response': root/'step-0-response.json'}[target]
        rewrite(path, {'changed': True})
    else:
        path = record/'child-intent.json' if target == 'child_intent' else root/'step-0-dispatch-unknown.json'
        mixed._save(path, {'changed': True})
    with pytest.raises(ComputerError):
        mixed.answer(root, 'Documents')
    assert not (root/'step-0-revision-1.json').exists()


@pytest.mark.parametrize('source_ids,window_ids', [(['s1'], None), ([], []), ([], ['w2']),
                                               ([], ['w1', 'w1']), ([], 'w1')])
def test_windows_answer_cannot_add_sources_or_widen_windows(ready_windows, source_ids, window_ids):
    root, _, _ = ready_windows
    reject(ready_windows)
    old = snapshot(root)
    with pytest.raises(ComputerError, match='revision_invalid'):
        mixed.answer(root, 'Documents', source_ids, window_ids=window_ids)
    assert snapshot(root) == old


def test_window_subset_can_only_shrink_across_repeated_answers(setup, monkeypatch):
    old_root, records = setup
    second = {**WINDOW, 'hwnd': 101, 'pid': 201}
    root = mixed.create('Select a window then edit Excel', records, [WINDOW, second],
                        parent=old_root.parent, task_base=mixed._config(old_root)[1]['task_base'])
    backend = ObservedBackend(control(bounds=[10, 10, 90, 30]))
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    rows = deepcopy(STEPS)
    rows[0]['window_ids'] = ['w1', 'w2']
    split = mixed.split(root, Client({'steps': rows}))
    mixed.approve(root, split['plan_sha256'])
    reject((root, records, backend))
    assert mixed.answer(root, 'Only the second window', window_ids=['w2'])['current_step']['window_ids'] == ['w2']
    reject((root, records, backend))
    with pytest.raises(ComputerError, match='revision_invalid'):
        mixed.answer(root, 'Also first', window_ids=['w1', 'w2'])
    assert mixed.answer(root, 'Its Documents tree')['current_step']['window_ids'] == ['w2']


def test_four_revisions_bound_rejections_and_preserve_exact_answers(ready_windows):
    root, _, _ = ready_windows
    expected = STEPS[0]['instruction']
    for n in range(5):
        result, _ = reject(ready_windows)
        assert result['clarification']['revision_count'] == n
        if n < 4:
            expected += f' 补充说明：Answer {n}'
            view = mixed.answer(root, f'Answer {n}')
            assert view['current_step']['instruction'] == expected
    with pytest.raises(ComputerError, match='revision_limit'):
        mixed.answer(root, 'fifth')


@pytest.mark.parametrize('reason', ['owned_window_requires_manual_attention', 'multiple_find_dialogs',
                                   'windows_application_blocked'])
def test_known_popup_only_recovers_before_model_and_preserves_prior_observation(ready_windows, reason):
    root, _, backend = ready_windows
    backend.attention = reason
    client = GoalClient()
    result = mixed.prepare(root, client)
    assert result['state'] == 'observation_blocked' and client.calls == []
    with pytest.raises(ComputerError, match='answer_unavailable'):
        mixed.answer(root, 'close it')
    with pytest.raises(ComputerError, match='prepare_unavailable'):
        mixed.prepare(root, client)
    old = snapshot(root)
    recovered = mixed.recover_observation(root)
    assert recovered['state'] == 'ready' and backend.observations == 1 and client.calls == []
    assert recovered['current_step'] == result['current_step']
    # A second blocked observation still has no model effect.
    assert mixed.prepare(root, client)['state'] == 'observation_blocked'
    assert client.calls == [] and backend.observations == 2
    mixed.recover_observation(root)
    backend.attention = None
    preview = mixed.prepare(root, client)
    assert preview['state'] == 'preview' and len(client.calls) == 1 and backend.observations == 3
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert mixed.inspect(root) == preview


@pytest.mark.parametrize('damage', ['unknown_reason', 'missing_windows', 'truncated', 'identity',
                                  'controls', 'dialogs', 'scope', 'application', 'native_exception'])
def test_unproven_pre_model_failures_cannot_recover_or_charge(ready_windows, damage):
    root, _, backend = ready_windows
    backend.attention = 'owned_window_requires_manual_attention'
    if damage == 'native_exception':
        backend.observe_error = RuntimeError('native interrupted')
    else:
        def change(raw):
            if damage == 'unknown_reason': raw['blocked_reason'] = 'unrecognized'
            if damage == 'missing_windows': raw['blocked_windows'] = []
            if damage == 'truncated': raw['truncated'] = True
            if damage == 'identity': raw['window']['pid'] += 1
            if damage == 'controls': raw['controls'] = [control()]
            if damage == 'dialogs': raw['dialogs'] = [{}]
            if damage == 'scope': raw['scope'] = 'screen'
            if damage == 'application': raw['application'] = 'wps'
        backend.observation_change = change
    client = GoalClient()
    with pytest.raises((ComputerError, RuntimeError)):
        mixed.prepare(root, client)
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError, match='recovery_unavailable'):
        mixed.recover_observation(root)
    with pytest.raises(ComputerError):
        mixed.prepare(root, client)
    assert client.calls == [] and backend.calls == []


@pytest.mark.parametrize('remove_record', [False, True])
def test_successful_record_cannot_silently_drop_new_protocol_fields(ready_windows, tmp_path, remove_record):
    root, _, _ = ready_windows
    result = mixed.prepare(root, GoalClient())
    binding = mixed._load(root/'step-0-plan.json')
    binding.pop('windows_planning_record')
    binding.pop('windows_planning_sha256')
    rewrite(root/'step-0-plan.json', binding)
    if remove_record:
        (root/'windows-planning').rename(tmp_path/'new-protocol-fixture')
    with pytest.raises(ComputerError):
        mixed.inspect(root)


def test_old_successful_windows_preview_without_new_protocol_still_loads(ready_windows, tmp_path):
    root, _, _ = ready_windows
    mixed.prepare(root, GoalClient())
    binding = mixed._load(root/'step-0-plan.json')
    binding.pop('windows_planning_record')
    binding.pop('windows_planning_sha256')
    rewrite(root/'step-0-plan.json', binding)
    intent = mixed._load(root/'step-0-intent.json')
    intent.pop('windows_planning_schema')
    rewrite(root/'step-0-intent.json', intent)
    (root/'step-0-response.json').rename(tmp_path/'new-response-fixture.json')
    # Preserve fixture evidence outside this task to emulate the actual old layout.
    (root/'windows-planning').rename(tmp_path/'new-protocol-fixture')
    assert mixed.inspect(root)['state'] == 'preview'


def test_completed_prefix_is_not_reobserved_after_current_windows_answer(ready_windows):
    root, records, backend = ready_windows
    # Replace only the disposable split fixture with two Windows steps before Office.
    split = mixed._load(root/'split.json')
    split['steps'].insert(1, {**deepcopy(STEPS[0]), 'instruction': 'Select Photos'})
    rewrite(root/'split-response.json', {'steps': split['steps']})
    rewrite(root/'split.json', split)
    rewrite(root/'approval.json', {'plan_sha256': digest(split)})
    first = mixed.prepare(root, GoalClient())
    mixed.execute(root, first['current']['plan_sha256'])
    assert len(backend.calls) == 1
    result = mixed.prepare(root, GoalClient({'conditions': []}))
    assert result['current_index'] == 1
    old = snapshot(root)
    mixed.answer(root, 'Photos is newly visible.')
    backend.controls = [control('Photos', bounds=[10, 10, 90, 30])]
    preview = mixed.prepare(root, GoalClient(target='Photos'))
    assert preview['current_index'] == 1 and len(backend.calls) == 1
    assert mixed.inspect(root) == preview
    result = mixed.execute(root, preview['current']['plan_sha256'])
    assert result['current_index'] == 2 and result['records'] == records and len(backend.calls) == 2
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())


def test_cancel_after_explicit_raw_response_is_pending_until_verified_not_retryable(ready_windows):
    root, _, backend = ready_windows
    stopped = False
    class StopClient(GoalClient):
        def complete(self, *args, **kwargs):
            nonlocal stopped
            result = super().complete(*args, **kwargs)
            stopped = True
            return result
    client = StopClient({'conditions': []})
    with pytest.raises(ComputerError, match='cancelled'):
        mixed.prepare(root, client, stop=lambda: stopped)
    record = root/'windows-planning'/'step-0'
    assert mixed._load(record/'response.json') == {'conditions': []}
    assert not (record/'outcome.json').exists()
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError):
        mixed.answer(root, 'Documents')
    with pytest.raises(ComputerError):
        mixed.prepare(root, client)
    assert len(client.calls) == 1 and backend.calls == []


@pytest.mark.parametrize('boundary', ['request.json', 'response.json', 'outcome.json', 'child-intent.json'])
def test_blocked_recovery_cannot_cross_any_model_or_child_boundary(ready_windows, boundary):
    root, _, backend = ready_windows
    backend.attention = 'owned_window_requires_manual_attention'
    assert mixed.prepare(root, GoalClient())['state'] == 'observation_blocked'
    mixed._save(root/'windows-planning'/'step-0'/boundary, {'unknown': True})
    with pytest.raises(ComputerError):
        mixed.recover_observation(root)
    assert not (root/'step-0-revision-1.json').exists()


def test_old_unrecorded_windows_rejection_is_never_inferred_from_error(setup):
    root, records = setup
    split = mixed.split(root, Client())
    mixed.approve(root, split['plan_sha256'])
    mixed._save(root/'step-0-intent.json', {'index': 0, 'split_sha256': split['plan_sha256'],
        'step': STEPS[0], 'records': records, 'session_root': None})
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError):
        mixed.answer(root, 'Documents')
    with pytest.raises(ComputerError):
        mixed.recover_observation(root)


def test_observation_and_answer_revisions_share_the_same_four_revision_limit(ready_windows):
    root, _, backend = ready_windows
    backend.attention = 'owned_window_requires_manual_attention'
    for n in range(4):
        assert mixed.prepare(root, GoalClient())['state'] == 'observation_blocked'
        assert mixed.recover_observation(root)['state'] == 'ready'
    backend.attention = None
    reject(ready_windows)
    with pytest.raises(ComputerError, match='revision_limit'):
        mixed.answer(root, 'Documents')


@pytest.mark.parametrize('part', ['raw_response', 'candidate_policy', 'revision_answer'])
def test_successful_revised_preview_rechecks_immutable_rejection_and_current_policy(ready_windows, monkeypatch, part):
    root, _, backend = ready_windows
    reject(ready_windows)
    mixed.answer(root, 'Use the Documents tree.')
    mixed.prepare(root, GoalClient())
    if part == 'raw_response':
        rewrite(root/'windows-planning'/'step-0'/'response.json', {'conditions': [{}]})
    elif part == 'candidate_policy':
        monkeypatch.setattr(backend, 'allowed', lambda *args: False)
    else:
        value = mixed._load(root/'step-0-revision-1.json')
        value['answer'] = 'Something different'
        rewrite(root/'step-0-revision-1.json', value)
    with pytest.raises(ComputerError):
        mixed.inspect(root)
    assert backend.calls == []
