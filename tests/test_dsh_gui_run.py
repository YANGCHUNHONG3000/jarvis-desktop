"""The optional GUI runner's authority boundary; no cloud/native/UI execution."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from agent_service import dsh_gui_run as gui, dsh_office, dsh_trial, office_edit, office_scope
from agent_service.computer import ComputerError, read_record, write_new
from test_office_edit import word_fixture, sheet_fixture


@pytest.fixture
def selection(tmp_path, monkeypatch):
    paths = [tmp_path / 'word.docx', tmp_path / 'sheet.xlsx']
    word_fixture(paths[0]); sheet_fixture(paths[1])
    records = [{'path': str(p), 'sha256': office_edit._hash(p)} for p in paths]
    calls = []
    def outputs(rows, **kwargs):
        calls.append(deepcopy(rows))
        for row in rows:
            if office_edit._hash(row['path']) != row['sha256']:
                raise ComputerError('test_managed_source_changed')
        return [{'kind': 'offline_managed', **deepcopy(row)} for row in rows]
    def verify(paths, refs, **kwargs):
        assert refs == outputs([{'path': str(p), 'sha256': ref['sha256']} for p, ref in zip(paths, refs)])
    monkeypatch.setattr(gui, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(gui.office_handoff, 'select_outputs', outputs)
    monkeypatch.setattr(gui.office_handoff, 'verify_references', verify)
    prepared = gui.prepare('把Word预算说明改为已复核，Excel金额改为82', records, base=tmp_path / 'runs')
    root, catalog = Path(prepared['root']), prepared['catalog']
    wi = next(i for i, row in enumerate(catalog['files'][0]['entries']) if row['at'] == {'paragraph_index': 1})
    si = next(i for i, row in enumerate(catalog['files'][1]['entries'])
              if row['at'] == {'sheet': '预算', 'cell': 'B2'})
    chosen = office_scope.selection_from_indices(catalog, [(0, wi), (1, si)])
    return root, chosen, records, calls


def test_prepare_and_selection_reuse_real_scope_snapshots(selection):
    root, chosen, records, calls = selection
    assert not (root / 'run-started.json').exists()
    assert not (root.parent.parent / 'claims').exists()
    config = gui._selection(root, chosen)
    assert config['records'] == records
    assert config['refs'] == chosen['artifact_refs']
    assert config['scope'] == [
        {'source_id': 'e1', 'locations': [{'at': {'paragraph_index': 1}}]},
        {'source_id': 'e2', 'locations': [{'at': {'sheet': '预算', 'cell': 'B2'}}]}]
    assert read_record(root / 'catalog.json') == read_record(next((root / 'p').glob('*/office-scopes/*/catalog.json')))
    assert calls


def test_selection_subset_renumbers_source_ids_and_keeps_managed_refs(selection):
    root, _, records, _ = selection
    catalog = read_record(root / 'catalog.json')
    index = next(i for i, row in enumerate(catalog['files'][1]['entries'])
                 if row['at'] == {'sheet': '预算', 'cell': 'B2'})
    chosen = office_scope.selection_from_indices(catalog, [(1, index)])
    config = gui._selection(root, chosen)
    assert config['records'] == [records[1]] and len(config['refs']) == 1
    assert config['scope'][0]['source_id'] == 'e1'


@pytest.mark.parametrize('damage', ['path', 'sha', 'location', 'duplicate', 'extra', 'files', 'refs', 'bool_index'])
def test_selection_rejects_noncanonical_or_changed_authority(selection, damage):
    root, original, _, _ = selection
    chosen = deepcopy(original)
    if damage == 'path': chosen['scope'][0]['path'] += '.other'
    elif damage == 'sha': chosen['scope'][0]['sha256'] = '0' * 64
    elif damage == 'location': chosen['scope'][0]['locations'][0]['paragraph_index'] = 999
    elif damage == 'duplicate': chosen['scope'][0]['locations'] *= 2
    elif damage == 'extra': chosen['scope'][0]['allowed_after'] = ['not selected']
    elif damage == 'files': chosen['files'] = chosen['files'][::-1]
    elif damage == 'refs': chosen['artifact_refs'][0]['sha256'] = '0' * 64
    else: chosen['scope'][0]['locations'][0]['paragraph_index'] = True
    with pytest.raises(ComputerError): gui._selection(root, chosen)
    assert not (root / 'run-started.json').exists()


def test_selection_reverifies_managed_source_bytes(selection):
    root, chosen, records, _ = selection
    Path(records[1]['path']).write_bytes(b'changed after scope preview')
    with pytest.raises(ComputerError, match='source_changed'): gui._selection(root, chosen)


def test_selection_cannot_exceed_office_twenty_position_limit(selection):
    root, _, _, _ = selection
    catalog = read_record(root / 'catalog.json')
    catalog['files'][0]['entries'] = [
        {'at': {'paragraph_index': i}, 'value': str(i), 'editable': True} for i in range(21)]
    (root / 'catalog.json').write_text(json.dumps(catalog), encoding='utf-8')
    chosen = office_scope.selection_from_indices(catalog, [(0, i) for i in range(21)])
    with pytest.raises(ComputerError, match='scope_invalid_or_over_20'): gui._selection(root, chosen)


def fake_runner(monkeypatch, *, inspect_error=False, process=None):
    captured = {}
    class Office:
        def __init__(self, root, instruction, records, scope, **kwargs):
            root = Path(root)
            root.mkdir(parents=True, exist_ok=True)
            if not (root / 'session.json').exists(): write_new(root / 'session.json', {'offline_fake': True})
            captured['office'] = {'root': root, 'instruction': instruction, 'records': records,
                                  'scope': scope, **kwargs}
        def inspect(self):
            if inspect_error: raise ComputerError('changed evidence')
            return {'blocked_unknown': False, 'batch_count': 0, 'artifact_refs': [], 'read_only': True}
        def tool_handler(self, payload):
            captured['tool'] = payload
            captured.setdefault('all_calls', []).append(payload['name'])
            return {'state': 'observed', 'effects': 'none'}
    class Model:
        def __init__(self, *args, **kwargs): captured['model_options'] = kwargs
        def complete(self, payload):
            captured['model_payload'] = payload
            return {'turn': {'type': 'text', 'text': 'Offline completion'}}
    class Process:
        def __init__(self, spec): captured['runtime'] = spec
        def run(self, init, model, handler, **kwargs):
            captured.update(init=init, runtime_options=kwargs)
            if process: return process(captured, model, handler)
            model({'offline': True})
            kwargs['on_event']({'kind': 'session_complete', 'test': 'wire only'})
            return {'status': 'completed', 'model_calls': 1, 'tool_calls': 0,
                    'session_events': [{'large_session': 'must not duplicate in result'}]}
    monkeypatch.setattr(dsh_office, 'OfficeSession', Office)
    monkeypatch.setattr(gui, 'DSHModel', Model)
    monkeypatch.setattr(gui, 'DSHProcess', Process)
    monkeypatch.setattr(gui, 'runtime_spec', lambda: 'offline-pinned-runtime')
    monkeypatch.setattr(gui, 'model_identity', lambda: {'model': 'offline-test'})
    return captured


def test_run_is_single_explicit_start_and_office_only(selection, monkeypatch):
    root, chosen, records, _ = selection
    captured = fake_runner(monkeypatch)
    callback = lambda plan: plan['sha256']
    result = gui.run(root, chosen, callback)
    assert result['complete'] is False and result['mode'] == 'dsh-gui-office'
    assert {tool['name'] for tool in captured['init']['tool_specs']} == {'office_observe', 'office_edit'}
    assert captured['init']['tool_specs'] == dsh_office.REVIEW_TOOL_SPECS
    assert captured['office']['review_mode'] is True and callable(captured['office']['review'])
    assert captured['office']['records'] == records and captured['office']['artifact_refs'] == chosen['artifact_refs']
    assert captured['init']['task'] == captured['office']['instruction'] == read_record(root / 'run-started.json')['config']['instruction']
    assert captured['model_options']['deadline'] > 0
    assert captured['runtime_options']['should_stop'] is captured['office']['stop']
    assert captured['model_options']['should_stop'] is captured['office']['stop']
    assert read_record(root / 'run-started.json')['automatic_tasks'] is False
    assert read_record(gui.CLAIMS / ('gui-' + root.name + '.json'))['output'] == str(root)
    assert 'session_events' not in result['upstream']
    assert read_record(root / 'wire-001.json')['test'] == 'wire only'
    before = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
    with pytest.raises((FileExistsError, ComputerError)): gui.run(root, chosen, callback)
    assert before == {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('seconds,review', [(29, lambda _: None), (601, lambda _: None), (True, lambda _: None), (60, None)])
def test_run_requires_explicit_review_and_valid_budget(selection, monkeypatch, seconds, review):
    root, chosen, _, _ = selection
    fake_runner(monkeypatch)
    with pytest.raises(ComputerError, match='run_invalid'): gui.run(root, chosen, review, seconds=seconds)
    assert not (root / 'run-started.json').exists() and not gui.CLAIMS.exists()


def test_run_cancelled_before_start_creates_no_claim(selection, monkeypatch):
    root, chosen, _, _ = selection
    fake_runner(monkeypatch)
    with pytest.raises(ComputerError, match='cancelled_before_start'):
        gui.run(root, chosen, lambda _: None, stop=lambda: True)
    assert not (root / 'run-started.json').exists() and not gui.CLAIMS.exists()


def test_run_review_uses_shared_deadline(selection, monkeypatch):
    root, chosen, _, _ = selection
    now, calls = [1.0], []
    monkeypatch.setattr(gui.time, 'monotonic', lambda: now[0])
    def process(captured, model, handler):
        now[0] = 1000.0
        assert captured['office']['stop']()
        assert captured['office']['review']({'sha256': 'a' * 64}) is None
        return {'status': 'cancelled', 'model_calls': 0, 'tool_calls': 0}
    fake_runner(monkeypatch, process=process)
    gui.run(root, chosen, lambda plan: calls.append(plan) or plan['sha256'])
    assert calls == []


@pytest.mark.parametrize('decision', [None, '0' * 64])
def test_run_review_rejection_stops_later_proposals(selection, monkeypatch, decision):
    root, chosen, _, _ = selection
    shown = []
    def process(captured, model, handler):
        review = captured['office']['review']
        assert review({'sha256': 'a' * 64}) == decision
        assert captured['office']['stop']()
        assert review({'sha256': 'b' * 64}) is None
        return {'status': 'cancelled', 'model_calls': 0, 'tool_calls': 0}
    fake_runner(monkeypatch, process=process)
    gui.run(root, chosen, lambda plan: shown.append(plan) or decision)
    assert len(shown) == 1


def test_run_keeps_failed_inspection_guarded(selection, monkeypatch):
    root, chosen, _, _ = selection
    fake_runner(monkeypatch, inspect_error=True)
    result = gui.run(root, chosen, lambda _: None)
    assert result['office_inspect_error'] == 'dsh_gui_office_evidence_invalid'
    with pytest.raises(ComputerError, match='prior_office_evidence_invalid'):
        dsh_trial.protected_resources(gui.CLAIMS)


def test_inspect_reopens_without_callback_or_model_and_preserves_bytes(selection, monkeypatch):
    root, chosen, _, _ = selection
    fake_runner(monkeypatch)
    gui.run(root, chosen, lambda _: None)
    captured = fake_runner(monkeypatch)
    monkeypatch.setattr(gui, 'DSHModel', lambda *a, **k: pytest.fail('inspection started a model'))
    monkeypatch.setattr(gui, 'DSHProcess', lambda *a, **k: pytest.fail('inspection started runtime'))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}
    result = gui.inspect(root)
    assert result['office']['read_only'] and captured['office']['review_mode'] is True
    assert captured['office'].get('review') is None
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('unknown', [False, True])
def test_shared_guard_distinguishes_stopped_known_none_from_unknown(tmp_path, unknown):
    claims, prior = tmp_path / 'claims', tmp_path / 'prior'
    claims.mkdir(); prior.mkdir()
    write_new(claims / 'gui-old.json', {'output': str(prior), 'mode': 'dsh-gui-office'})
    write_new(prior / 'result.json', {'mode': 'dsh-gui-office', 'status': 'stopped',
                                    'office': {'blocked_unknown': unknown}})
    if unknown:
        with pytest.raises(ComputerError, match='prior_office_unknown_no_replay'): dsh_trial.protected_resources(claims)
    else: assert dsh_trial.protected_resources(claims) == ([], [])


def test_actual_dsh_core_registers_review_tools_without_cloud_or_execution():
    from agent_service.dsh_runtime import DSHProcess, runtime_spec
    calls = []
    def model(payload):
        calls.append(payload)
        assert {tool['name'] for tool in payload['tools']} == {'office_observe', 'office_edit'}
        return {'turn': {'type': 'text', 'text': 'Offline registration verified'}}
    result = DSHProcess(runtime_spec()).run({'task': 'Register bounded review tools', 'system': 'Use tools',
        'model': 'offline-test', 'max_steps': 1, 'tool_specs': dsh_office.REVIEW_TOOL_SPECS}, model,
        lambda _: pytest.fail('registration should not execute'), timeout_seconds=15)
    assert result['status'] == 'completed' and result['tool_calls'] == 0 and len(calls) == 1


def mixed_selection(selection, monkeypatch):
    from test_dsh_desktop import WINDOW
    old_root, chosen, records, _ = selection
    backend = type('ListingOnly', (), {})()
    backend.windows = [deepcopy(WINDOW), {**deepcopy(WINDOW), 'hwnd': 101,
                       'profile': 'unsupported', 'class_name': 'UnsupportedClass'}]
    backend.calls = []
    def listing(**kwargs):
        backend.calls.append(kwargs)
        assert callable(kwargs['stop'])
        return deepcopy(backend.windows)
    backend.list_windows = listing
    monkeypatch.setattr(gui, 'AutoWindowsBackend', lambda **kwargs: backend)
    prepared = gui.prepare(read_record(old_root / 'input.json')['instruction'], records,
                           base=old_root.parent, include_windows=True)
    return Path(prepared['root']), chosen, backend, prepared['windows']


def fake_desktop(monkeypatch, captured, *, fault=None, inspect_error=False):
    class Desktop:
        def __init__(self, root, instruction, windows, backend=None, **kwargs):
            root = Path(root); root.mkdir(parents=True, exist_ok=True)
            if not (root / 'session.json').exists(): write_new(root / 'session.json', {'offline_fake': True})
            self.backend = backend
            captured['desktop'] = {'instruction': instruction, 'windows': deepcopy(windows), 'backend': backend, **kwargs}
        def tool_handler(self, payload):
            captured.setdefault('desktop_calls', []).append(payload['name'])
            captured.setdefault('all_calls', []).append(payload['name'])
            if fault == 'unknown': raise ComputerError('dsh_desktop_unknown_no_replay')
            return {'state': 'blocked' if fault else 'verified', 'effects': 'none' if fault else 'verified',
                    'code': fault or ''}
        def inspect(self):
            if inspect_error: raise ComputerError('changed desktop evidence')
            return {'blocked': 'dsh_desktop_unknown_no_replay' if fault == 'unknown' else None,
                    'reopened_read_only': self.backend is None, 'stage': {}, 'metrics': {'actions': 0}}
    monkeypatch.setattr(gui, 'DirectDesktopSession', Desktop)


def test_prepare_windows_is_explicit_supported_read_only_and_bound(selection, monkeypatch):
    root, chosen, backend, windows = mixed_selection(selection, monkeypatch)
    assert len(windows) == 1 and len(backend.calls) == 1
    assert gui.select_window(root, 0) == windows[0]
    windows[0]['title'] = 'changed returned copy'
    assert gui.select_window(root, 0)['title'] != windows[0]['title']
    assert not (root / 'run-started.json').exists() and not gui.CLAIMS.exists()


@pytest.mark.parametrize('index', [None, True, False, -1, 1, '0'])
def test_mixed_requires_one_valid_explicit_index_without_office_downgrade(selection, monkeypatch, index):
    root, chosen, backend, _ = mixed_selection(selection, monkeypatch)
    with pytest.raises(ComputerError, match='window_selection_invalid'):
        gui.run(root, chosen, lambda _: None, window_index=index)
    assert len(backend.calls) == 1 and not (root / 'run-started.json').exists()


def test_office_prepare_cannot_grant_windows_by_supplied_index(selection, monkeypatch):
    root, chosen, _, _ = selection
    monkeypatch.setattr(gui, 'AutoWindowsBackend', lambda **kwargs: pytest.fail('unauthorized window observation'))
    with pytest.raises(ComputerError, match='window_selection_invalid'):
        gui.run(root, chosen, lambda _: None, window_index=0)
    assert not (root / 'run-started.json').exists()


@pytest.mark.parametrize('change', ['saved_list', 'live_metadata'])
def test_changed_window_metadata_stops_before_claim_or_model(selection, monkeypatch, change):
    root, chosen, backend, _ = mixed_selection(selection, monkeypatch)
    if change == 'saved_list':
        packet = read_record(root / 'windows.json'); packet['windows'][0]['title'] = 'tampered'
        (root / 'windows.json').write_text(json.dumps(packet), encoding='utf-8')
    else: backend.windows[0]['title'] = 'live title changed'
    with pytest.raises(ComputerError, match='window_(selection_invalid|changed)'):
        gui.run(root, chosen, lambda _: None, window_index=0)
    assert not gui.CLAIMS.exists() and not (root / 'run-started.json').exists()


def test_mixed_loop_uses_original_order_shared_scope_and_protected_resources(selection, monkeypatch):
    root, chosen, backend, windows = mixed_selection(selection, monkeypatch)
    blocked, evidence = [{'owner_hwnd': 909, 'owner_pid': 808}], [{'file': 'offline-old-proof', 'sha256': 'f' * 64}]
    monkeypatch.setattr(gui, 'protected_resources', lambda claims: (deepcopy(blocked), deepcopy(evidence)))
    order = []
    def process(captured, model, handler):
        for name in ('office_observe', 'desktop_observe', 'office_observe'):
            order.append(name)
            handler({'request_id': str(len(order)), 'name': name, 'arguments': {}})
        assert not captured['office']['stop']()
        return {'status': 'completed', 'model_calls': 0, 'tool_calls': 3}
    captured = fake_runner(monkeypatch, process=process)
    fake_desktop(monkeypatch, captured)
    result = gui.run(root, chosen, lambda _: None, window_index=0)
    assert result['mode'] == 'dsh-gui-mixed' and result['status'] == 'finished' and not result['complete']
    assert order == ['office_observe', 'desktop_observe', 'office_observe']
    assert {tool['name'] for tool in captured['init']['tool_specs']} == {
        'office_observe', 'office_edit', 'desktop_observe', 'desktop_step'}
    assert 'never move a later Office edit before' in captured['init']['system']
    assert captured['init']['max_steps'] == 8 and captured['runtime_options']['timeout_seconds'] == 600
    desktop = read_record(root / 'run-started.json')['config']['desktop']
    assert desktop['scope']['blocked_resources'] == blocked and desktop['sources'] == evidence
    assert desktop['scope']['states'] == sorted(gui.DIRECT_STATES)
    assert desktop['scope']['instruction'] == captured['office']['instruction']
    assert read_record(root / 'case.json') == {'windows': windows}
    assert captured['desktop']['stop'] is captured['office']['stop']
    assert len(backend.calls) == 2


def test_old_protected_selected_window_cannot_be_reapproved(selection, monkeypatch):
    root, chosen, _, windows = mixed_selection(selection, monkeypatch)
    blocked = [{'owner_hwnd': windows[0]['hwnd'], 'owner_pid': windows[0]['pid']}]
    monkeypatch.setattr(gui, 'protected_resources', lambda _: (blocked, []))
    with pytest.raises(ComputerError, match='protected_resource'):
        gui.run(root, chosen, lambda _: None, window_index=0)
    assert not gui.CLAIMS.exists()


@pytest.mark.parametrize('fault', ['unknown', 'windows_evidence_changed', 'dsh_desktop_stale_observation'])
def test_mixed_router_stops_unknown_and_integrity_but_allows_known_stale(selection, monkeypatch, fault):
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    def process(captured, model, handler):
        handler({'request_id': 'desktop', 'name': 'desktop_step', 'arguments': {}})
        handler({'request_id': 'office', 'name': 'office_observe', 'arguments': {}})
        return {'status': 'completed', 'model_calls': 0, 'tool_calls': 2}
    captured = fake_runner(monkeypatch, process=process)
    fake_desktop(monkeypatch, captured, fault=fault)
    result = gui.run(root, chosen, lambda _: None, window_index=0)
    if fault == 'dsh_desktop_stale_observation':
        assert captured['tool']['name'] == 'office_observe' and result['status'] == 'finished'
    else:
        assert 'tool' not in captured and result['status'] == 'stopped'
        assert captured['office']['stop']()
        assert read_record(root / 'case.json')['windows']
        if fault == 'windows_evidence_changed':
            assert result['inspect_error'] == fault
            with pytest.raises(ComputerError, match='prior_evidence_invalid'): dsh_trial.protected_resources(gui.CLAIMS)


def test_mixed_desktop_inspection_error_persists_shared_guard(selection, monkeypatch):
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    captured = fake_runner(monkeypatch)
    fake_desktop(monkeypatch, captured, inspect_error=True)
    result = gui.run(root, chosen, lambda _: None, window_index=0)
    assert result['inspect_error'] == 'dsh_gui_desktop_evidence_invalid'
    with pytest.raises(ComputerError, match='prior_evidence_invalid'): dsh_trial.protected_resources(gui.CLAIMS)
    with pytest.raises(ComputerError, match='desktop_evidence_invalid'): gui.inspect(root)


def test_mixed_inspect_reopens_scopes_without_backend_model_or_changes(selection, monkeypatch):
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    captured = fake_runner(monkeypatch)
    fake_desktop(monkeypatch, captured)
    gui.run(root, chosen, lambda _: None, window_index=0)
    monkeypatch.setattr(gui, 'AutoWindowsBackend', lambda **kwargs: pytest.fail('inspect created native backend'))
    monkeypatch.setattr(gui, 'DSHModel', lambda *a, **k: pytest.fail('inspect created model'))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}
    checked = gui.inspect(root)
    assert captured['desktop']['backend'] is None and checked['desktop']['reopened_read_only']
    assert captured['office'].get('review') is None
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()}


def test_mixed_inspect_cannot_create_missing_session(selection, monkeypatch):
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    captured = fake_runner(monkeypatch); fake_desktop(monkeypatch, captured)
    gui.run(root, chosen, lambda _: None, window_index=0)
    (root / 'desktop' / 'session.json').unlink()
    with pytest.raises(ComputerError, match='binding_changed'): gui.inspect(root)
    assert not (root / 'desktop' / 'session.json').exists()


def test_mixed_inspect_cannot_downgrade_desktop_guard_by_result_mode(selection, monkeypatch):
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    captured = fake_runner(monkeypatch); fake_desktop(monkeypatch, captured)
    gui.run(root, chosen, lambda _: None, window_index=0)
    result = read_record(root / 'result.json'); result['mode'] = 'dsh-gui-office'
    (root / 'result.json').write_text(json.dumps(result), encoding='utf-8')
    with pytest.raises(ComputerError, match='binding_changed'): gui.inspect(root)


def test_actual_dsh_core_runs_mixed_tools_in_requested_order_without_cloud(selection, monkeypatch):
    from agent_service.dsh_runtime import DSHProcess, runtime_spec
    root, chosen, _, _ = mixed_selection(selection, monkeypatch)
    captured = fake_runner(monkeypatch); fake_desktop(monkeypatch, captured)
    expected = ['office_observe', 'desktop_observe', 'office_observe']
    class ScriptedModel:
        def __init__(self, *args, **kwargs): self.calls = 0
        def complete(self, payload):
            assert {tool['name'] for tool in payload['tools']} == {
                'office_observe', 'office_edit', 'desktop_observe', 'desktop_step'}
            self.calls += 1
            if self.calls <= len(expected):
                return {'turn': {'type': 'tool_call', 'id': f'offline-{self.calls}',
                                'name': expected[self.calls-1], 'arguments': {}}}
            return {'turn': {'type': 'text', 'text': 'Offline order verified'}}
    monkeypatch.setattr(gui, 'DSHProcess', DSHProcess)
    monkeypatch.setattr(gui, 'runtime_spec', runtime_spec)
    monkeypatch.setattr(gui, 'DSHModel', ScriptedModel)
    result = gui.run(root, chosen, lambda _: None, window_index=0, seconds=30)
    assert result['status'] == 'finished', result
    assert result['upstream']['model_calls'] == 4 and result['upstream']['tool_calls'] == 3
    assert captured['all_calls'] == expected
