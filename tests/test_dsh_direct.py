"""Direct DSH boundary checks; no UI, network or project API calls."""
from copy import deepcopy
import json

import pytest

from agent_service import dsh_desktop as legacy, dsh_direct as direct, windows_task as task
from agent_service.computer import ComputerError, digest
from test_dsh_desktop import Backend, WINDOW, INSTRUCTION, scope, step, protected_scope


@pytest.fixture(autouse=True)
def no_global_discovery(monkeypatch):
    from agent_service import windows_visual_memory
    monkeypatch.setattr(windows_visual_memory, 'discover', lambda windows: [])


def session(tmp_path, backend=None, authorization=None):
    backend = backend or Backend()
    return direct.DirectDesktopSession(tmp_path / 'direct', INSTRUCTION, [WINDOW], backend,
                                       scope=authorization or scope()), backend


def test_direct_two_decisions_use_original_executor_without_stage_scheduler(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('stage scheduler called')
    for name in ('create', 'advance', 'execute'):
        monkeypatch.setattr(legacy.stages, name, forbidden)
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'observe1')
    assert backend.observations == 1
    first = job.desktop_step(step(packet), 'step1')
    assert first['state'] == 'verified' and backend.actions == ['select']
    second_packet = job.desktop_observe({}, 'observe2')
    second = job.desktop_step(step(second_packet, 'expanded', ''), 'step2')
    assert second['state'] == 'verified' and backend.actions == ['select', 'expand']
    proof = job.inspect()
    assert proof['contract'] == direct.CONTRACT
    assert proof['metrics']['actions'] == 2
    assert len(proof['stage']['completed_stages']) == 2
    assert proof['stage']['task_completion'] == 'requires_independent_acceptance'
    assert not list(job.root.glob('stages*'))
    assert task._load(job.root / 'session.json')[0]['schema'] == 2
    for row in job._records():
        assert row['scan']['task']['stage_binding'] == {'root': str(job.root), 'number': row['row']['number']}
        assert row['scan']['attempts'] == 1
    assert 'private title' not in json.dumps(packet)
    assert 'targets' not in packet and 'task_root' not in first


@pytest.mark.parametrize('status, items', [
    ('needs_window_visible', []), ('file_list_unavailable', []),
    ('no_visible_items', []),
    ('visible_items_observed', [{'control_id': 'file', 'name': 'Visible file.xlsx'}])])
def test_direct_read_only_file_names_and_visibility_status_survive_no_candidates(tmp_path, status, items):
    backend = Backend()
    backend.state['controls'] = []
    backend.state['explorer_content'] = {'status': status, 'scope': 'visible_items_only',
                                        'items': items, 'absence_proves_empty': False}
    job, backend = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'observe')
    observed = packet['context']['windows'][0]
    assert observed['candidates'] == []
    assert observed['explorer_content'] == backend.state['explorer_content']
    assert packet['ordinary_candidates_available'] is False
    assert packet['effects'] == 'none' and backend.actions == []
    assert job.inspect()['stage']['required_information_verified'] is False


def test_cached_reply_and_restart_are_read_only_without_constructing_backend(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'o')
    args = step(packet)
    reply = job.desktop_step(args, 's')
    before = backend.observations, list(backend.actions)
    assert job.desktop_step(args, 's') == reply
    reopened = direct.DirectDesktopSession(job.root, INSTRUCTION, [WINDOW], scope=scope())
    assert reopened.desktop_step(args, 's') == reply
    assert reopened.desktop_observe({}, 'new')['code'] == 'dsh_desktop_restart_read_only'
    assert reopened.inspect()['reopened_read_only']
    assert reopened.backend is None
    assert (backend.observations, backend.actions) == before
    with pytest.raises(ComputerError, match='binding_changed'):
        legacy.DesktopSession(job.root, INSTRUCTION, [WINDOW], scope=scope())


def test_latest_packet_and_semantic_repeat_are_rejected(tmp_path):
    job, backend = session(tmp_path)
    old = job.desktop_observe({}, 'o1')
    packet = job.desktop_observe({}, 'o2')
    assert job.desktop_step(step(old), 'old')['code'] == 'dsh_desktop_stale_observation'
    assert job.desktop_step(step(packet), 's')['ok']
    assert job.desktop_step(step(packet), 'old2')['code'] == 'dsh_desktop_stale_observation'
    current = job.desktop_observe({}, 'o3')
    repeated = job.desktop_step(step(current), 'repeat')
    assert repeated['code'] == 'dsh_direct_completed_target_repeated'
    assert backend.actions == ['select']


def test_native_drift_uses_fresh_executor_reads_not_packet_completion(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'o')
    backend.state['controls'][0]['selected'] = True
    result = job.desktop_step(step(packet), 's')
    assert result['ok'] and backend.observations > 1 and not backend.actions
    assert job.inspect()['metrics']['actions'] == 0


def test_native_auto_receipt_is_still_mandatory(tmp_path):
    from agent_service.windows_access import AutoWindowsBackend
    from agent_service.windows_auto import PROVIDER_BINDING
    backend = Backend()
    backend.provider_binding = deepcopy(PROVIDER_BINDING)
    backend.allowed = AutoWindowsBackend.allowed
    backend.state['controls'][0]['bounds'] = [1, 2, 101, 22]
    job, _ = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'o')
    result = job.desktop_step(step(packet), 's')
    assert result['state'] == 'unknown' and backend.actions == ['select']
    assert job.inspect()['blocked'] == 'dsh_desktop_unknown_no_replay'


@pytest.mark.parametrize('where', ['result', 'exception', 'parent_pending'])
def test_unknown_and_missing_parent_result_never_replay(tmp_path, monkeypatch, where):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'o')
    if where == 'parent_pending':
        task._save(job.root / 'requests' / '0002.intent.json', {
            'schema': 1, 'request_id': 's', 'name': 'desktop_step',
            'arguments': step(packet), 'call_id': None})
    elif where == 'exception':
        monkeypatch.setattr(task, 'run', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('secret')))
    else:
        backend.unknown = True
    assert job.desktop_step(step(packet), 's')['state'] == 'unknown'
    before = backend.observations, list(backend.actions)
    assert job.desktop_observe({}, 'new')['state'] == 'unknown'
    assert (backend.observations, backend.actions) == before
    assert job.inspect()['blocked'] in {'dsh_desktop_unknown_no_replay', 'dsh_desktop_pending_unknown'}
    assert 'secret' not in json.dumps(job.inspect())


def test_special_states_explicitly_unsupported_with_no_fallback(tmp_path):
    job, backend = session(tmp_path, authorization=scope(['selected', 'information', 'close_find', 'next_hit']))
    packet = job.desktop_observe({}, 'o')
    assert set(direct.UNSUPPORTED) == set(packet['context']['unsupported_capabilities'])
    for number, state in enumerate(('information', 'close_find', 'next_hit')):
        args = step(packet)
        args['conditions'][0]['state'] = state
        result = job.desktop_step(args, f's{number}')
        assert result['code'] == 'dsh_direct_capability_unsupported' and result['effects'] == 'none'
    assert backend.observations == 1 and not backend.actions
    assert not list(job.root.glob('direct-*.json'))


def test_future_find_is_hidden_and_no_ordinary_target_is_explicit(tmp_path, monkeypatch):
    from agent_service import windows_access as access
    backend = Backend()
    backend.state['controls'] = []
    monkeypatch.setattr(access, 'allowed', lambda *a, **k: True)
    monkeypatch.setattr(access, 'candidates', lambda *a, **k: [{'control_id': None, 'action': 'open_find', 'value': ''}])
    job, _ = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'o')
    assert packet['context']['windows'][0]['candidates'] == []
    assert packet['ordinary_candidates_available'] is False
    assert 'future_find' in packet['unsupported_capabilities']
    assert not backend.actions


def test_owner_seen_only_by_execution_is_refused_without_effect(tmp_path):
    job, backend = session(tmp_path, authorization=protected_scope())
    packet = job.desktop_observe({}, 'o')
    backend.state['controls'][0]['runtime_id'] = [42, job.scope['blocked_resources'][0]['owner_hwnd'], 1]
    result = job.desktop_step(step(packet), 's')
    assert result['state'] == 'blocked' and result['effects'] == 'none'
    assert result['code'] == 'dsh_desktop_protected_resource'
    assert not backend.actions


def test_raw_child_run_is_rejected_even_after_success_and_restart(tmp_path):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'o')
    assert job.desktop_step(step(packet), 's')['ok']
    child = job._records()[0]['root']
    before = backend.observations, list(backend.actions)
    for _ in range(2):
        with pytest.raises(ComputerError, match='dsh_direct_live_parent_required'):
            task.run(child, backend)
    assert (backend.observations, backend.actions) == before
    assert len(list((child / 'attempts').iterdir())) == 1


def test_disappearing_find_cannot_turn_value_into_open_find(tmp_path, monkeypatch):
    from agent_service import windows_access as access
    window = {**WINDOW, 'image': 'C:/WPS/wps.exe', 'class_name': 'OpusApp', 'profile': 'observe_only'}
    instruction = 'Find budget'
    authorization = {'schema': 1, 'instruction': instruction, 'windows': [window], 'states': ['value']}
    backend = Backend()
    backend.state.update(window=window, application='wps', dialogs=[{'hwnd': 120, 'title': 'Find'}])
    backend.state['controls'] = [{'id': 'field', 'type': 'ComboBox', 'name': '查找内容(N)',
        'automation_id': '', 'owner_hwnd': 120, 'patterns': ['set_value'], 'value': '', 'enabled': True, 'visible': True}]
    backend.candidates = access.candidates
    job = direct.DirectDesktopSession(tmp_path / 'direct', instruction,
        [window], backend, scope=authorization)
    packet = job.desktop_observe({}, 'o')
    rows = packet['context']['windows'][0]['candidates']
    target = next(r for r in rows if r['type'] == 'ComboBox' and 'value' in r['states'])
    original = backend.candidates
    def candidates(observation, condition):
        if not observation['controls']:
            return [{'control_id': None, 'action': 'open_find', 'value': ''}]
        return original(observation, condition)
    backend.candidates = candidates
    backend.state['controls'] = []
    args = {'observation_id': packet['observation_id'], 'stage_instruction': instruction,
            'remaining_instruction': '', 'conditions': [{'id': target['id'], 'state': 'value',
                'value': 'budget', 'retain': False}]}
    result = job.desktop_step(args, 's')
    assert result['effects'] == 'none' and result['code'] == 'dsh_direct_preparation_unsupported'
    assert not backend.actions


@pytest.mark.parametrize('mutation', ['packet', 'native_task', 'native_outcome', 'parent_request', 'record'])
def test_parent_and_native_evidence_tampering_is_rejected(tmp_path, mutation):
    job, backend = session(tmp_path)
    packet = job.desktop_observe({}, 'o')
    if mutation == 'packet':
        path = next((job.root / 'packets').glob('*.json'))
        row = task._load(path)[0]
        row['targets']['W1C1']['selector']['name'] = 'wrong target'
        path.write_text(json.dumps(row), encoding='utf-8')
        result = job.desktop_step(step(packet), 's')
        assert result['effects'] == 'none' and not backend.actions
        return
    job.desktop_step(step(packet), 's')
    child = job._records()[0]['root']
    path = {'native_task': child / 'task.json',
            'native_outcome': child / 'attempts' / '0001' / 'outcome.json',
            'parent_request': job.root / 'requests' / '0002.intent.json',
            'record': job.root / 'direct-01.json'}[mutation]
    row = task._load(path)[0]
    row['unexpected'] = True
    path.write_text(json.dumps(row), encoding='utf-8')
    before = backend.observations, list(backend.actions)
    with pytest.raises(ComputerError):
        job.desktop_step(step(packet), 's')
    assert (backend.observations, backend.actions) == before


def test_large_observation_is_shared_once_and_all_targets_round_trip(tmp_path):
    backend = Backend()
    control = backend.state['controls'][0]
    backend.state['controls'] = [{**deepcopy(control), 'id': f'c{i}', 'name': f'Document {i}',
        **({'type': 'Pane', 'patterns': []} if i < 82 else {}),
        'ancestors': [{'type': 'Pane', 'name': 'Common parent ' + 'x' * 200, 'automation_id': ''}]}
        for i in range(100)]
    job, _ = session(tmp_path, backend)
    packet = job.desktop_observe({}, 'o')
    assert packet['state'] == 'observed'
    path = job.root / 'packets' / '0001.json'
    saved = task._load(path)[0]
    assert path.stat().st_size < direct.PACKET_LIMIT
    assert len(saved['observations']) == 1 and len(saved['targets']) == 18
    targets = job._packet_targets(saved)
    assert len({id(t[0]) for t in targets.values()}) == 1
    for number, target in enumerate(targets.values()):
        assert target[1]['name'] == f'Document {number + 82}'
    assert not backend.actions


def test_packet_byte_limit_rejects_before_writing_unreadable_evidence(tmp_path, monkeypatch):
    job, backend = session(tmp_path)
    monkeypatch.setattr(direct, 'PACKET_LIMIT', 100)
    packet = job.desktop_observe({}, 'o')
    assert packet['code'] == 'dsh_direct_packet_limit' and packet['effects'] == 'none'
    assert not list((job.root / 'packets').glob('*.json')) and not backend.actions


@pytest.mark.parametrize('mutation', ['index', 'hash', 'missing_control'])
def test_shared_observation_references_are_checked_without_dispatch(tmp_path, mutation):
    job, backend = session(tmp_path)
    job.desktop_observe({}, 'o')
    saved = task._load(job.root / 'packets' / '0001.json')[0]
    if mutation == 'index':
        saved['targets']['W1C1']['observation'] = 5
    elif mutation == 'hash':
        saved['observations'][0]['sha256'] = '0' * 64
    else:
        saved['targets']['W1C1']['selector']['name'] = 'Absent'
    with pytest.raises(ComputerError, match='dsh_direct_packet_invalid'):
        job._packet_targets(saved)
    assert not backend.actions
