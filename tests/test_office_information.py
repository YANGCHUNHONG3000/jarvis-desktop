from copy import deepcopy
import json
from pathlib import Path

import pytest

from agent_service import office_information as info, office_information_host as host
from agent_service import windows_stages as stages, windows_task as task, windows_intent as intent
from agent_service.windows_access import AutoWindowsBackend
from agent_service.computer import ComputerError, digest, write_new

WINDOW = {'hwnd': 10, 'pid': 20, 'created': 'fixture', 'image': 'C:/WPS/wps.exe',
          'class_name': 'OpusApp', 'title': 'fixture.docx', 'profile': 'observe_only'}


def native_capture_value():
    from agent_service import office_information_native as native
    value = native._statistics(['字数', '21', '字符数（不计空格）', '37'])
    value['statistics_scope'] = native._statistics_checkbox({'controls': [
        {'id': 'scope', 'runtime_id': [1, 2], 'type': 'CheckBox', 'visible': True,
         'name': '包括文本框、脚注和尾注', 'checked': 0}]})
    return value


def fixture_candidate(tmp_path, capability='word.statistics'):
    root = tmp_path / 'discovery'
    root.mkdir()
    proof = {'window': WINDOW, 'effects': 'none', 'registered': [capability], 'adapter': info.provider_binding(),
             'document': {'path': 'C:/fixture.docx', 'sha256': 'a' * 64, 'size': 20,
                          'mtime_ns': 100, 'active': True, 'saved': True, 'read_only': False},
             'view_binding': {'hwnd': 10, 'sheet_name': 'Data', 'sheet_index': 1}}
    proof['scope'] = {'kind': 'whole_document', 'selection': {'start': 0, 'end': 0, 'collapsed': True}}
    proof['values'] = {'display_formulas': False}
    proof['workbook_semantics'] = {'sheets': [{'name': 'Data', 'values': [[1, '=A1+1']]}]}
    proof['semantic_snapshot_sha'] = digest(proof['workbook_semantics'])
    write_new(root / 'native-request.json', {'operation': 'discover', 'window': WINDOW})
    write_new(root / 'native-result.json', {'ok': True, 'result': proof})
    return info.candidates_for(proof, root)[0], proof


def observed():
    return {'window': deepcopy(WINDOW), 'application': 'wps', 'scope': 'visible_controls',
            'controls': [], 'dialogs': [], 'truncated': False}


class Backend(AutoWindowsBackend):
    def __init__(self, parent, candidate):
        super().__init__(parent)
        self.candidate = candidate

    def observe(self, window, *, stop):
        return observed()

    def information_options(self, window, *, stop):
        return [deepcopy(self.candidate)]

    @staticmethod
    def allowed(*args):
        return False


class Client:
    def complete(self, system, wire, **kwargs):
        candidates = json.loads(wire)['windows'][0]['candidates']
        assert len(candidates) == 1 and candidates[0]['type'] == 'OfficeInformation'
        assert 'path' not in wire and 'sha256' not in wire
        return {'stage_instruction': '读取注册信息资源并完成核验', 'remaining_instruction': '',
                'conditions': [{'id': candidates[0]['id'], 'state': 'information',
                                'value': True, 'retain': False}]}


def native_fixture(monkeypatch, proof):
    actions = []
    failure = {'phase': None}

    def run(request, directory, *, stop, **kwargs):
        request = deepcopy(request)
        if request['phase'] != 'inspect' and failure.get('mutation'):
            mutation = failure['mutation']
            if mutation == 'desired': request['desired'] = not request['desired']
            elif mutation == 'binding': request['binding']['document']['path'] = 'C:/unapproved.xlsx'
            elif mutation == 'phase': request['phase'] = 'readback'
            elif mutation == 'resource': request['resource'] = {'root': 'C:/fake', 'sha256': 'b' * 64, 'result': {}}
            elif mutation == 'adapter': request['adapter']['version'] = 999
            elif mutation == 'dispatch': request['dispatch']['intent_sha256'] = 'b' * 64
        directory = Path(directory)
        write_new(directory / 'native-request.json', request)
        phase = request['phase']
        raw = {'window': WINDOW, 'document': proof['document'], 'verified': True,
               'adapter': request['adapter'], 'scope': proof['scope'],
               'capability_id': request['capability_id'], 'phase': phase,
               'resource': proof['view_binding'] if request['capability_id'] == 'excel.display_formulas' else
                           {'hwnd': 30, 'pid': 20, 'created': 'original panel'},
               'source': 'fixture native UIA and independently bound document'}
        if phase == 'inspect':
            raw['satisfied'] = request['desired_phase'] in actions
            return raw
        info.verify_information_dispatch(request, directory)
        write_new(directory / 'native-intent.json', {'request_sha': digest(request)})
        actions.append(phase)
        if failure['phase'] == phase:
            raise ComputerError('fixture_native_unknown')
        raw['value'] = native_capture_value() if phase == 'capture' else True
        if request['capability_id'] == 'excel.display_formulas':
            raw.update(actual_saved=False, view_effect={'property': 'DisplayFormulas',
                'before': {'value': False, 'saved': True}, 'after': {'value': request['desired'], 'saved': False},
                'semantic_snapshot_sha': proof['semantic_snapshot_sha'], 'input_epoch': 100,
                'document_unchanged': True, 'semantics_unchanged': True})
            if phase == 'readback' and failure.get('changed_readback_effect'):
                raw['view_effect']['input_epoch'] += 1
        write_new(directory / 'native-outcome.json', {'ok': True, 'result': raw})
        return raw

    monkeypatch.setattr(host, 'information_supervised', run, raising=False)
    return actions, failure


def prepare(tmp_path, monkeypatch, capability='word.statistics'):
    candidate, proof = fixture_candidate(tmp_path, capability)
    actions, failure = native_fixture(monkeypatch, proof)
    backend = Backend(tmp_path, candidate)
    root = stages.create('读取字数统计并关闭原面板', [observed()], parent=tmp_path,
                         provider_binding=backend.provider_binding)
    view = stages.advance(root, backend, Client(), task_base=tmp_path)
    return root, view, backend, actions, failure


def test_lifecycle_empty_remaining_cannot_omit_capture_and_close(tmp_path, monkeypatch):
    root, view, backend, actions, _ = prepare(tmp_path, monkeypatch)
    assert len(view['goal']['conditions']) == 3
    assert view['remaining_instruction'] == '' and not view['required_information_verified']
    assert not actions and not view['information_results']
    stages.execute(root, backend, pause_after_step=True)
    assert stages.load(root)['summary']['remaining'] == ['target_2', 'target_3']
    assert not stages.load(root)['information_results']
    stages.execute(root, Backend(tmp_path, backend.candidate), pause_after_step=True)
    capture = stages.load(root)
    assert capture['summary']['remaining'] == ['target_3']
    assert capture['information_results'][0]['value']['statistics']['words'] == 21
    assert not capture['required_information_verified']
    stages.execute(root, Backend(tmp_path, backend.candidate))
    complete = stages.load(root)
    assert actions == ['open', 'capture', 'close']
    assert complete['required_information_verified'] and complete['summary']['state'] == 'verified'
    stages.execute(root, Backend(tmp_path, backend.candidate))
    assert actions == ['open', 'capture', 'close']


def test_unknown_capture_never_replays_or_closes(tmp_path, monkeypatch):
    root, _, backend, actions, failure = prepare(tmp_path, monkeypatch)
    failure['phase'] = 'capture'
    stages.execute(root, backend)
    assert stages.load(root)['summary']['state'] == 'unknown'
    assert actions == ['open', 'capture']
    with pytest.raises(ComputerError, match='windows_unknown_requires_review'):
        stages.execute(root, Backend(tmp_path, backend.candidate))
    assert actions == ['open', 'capture']


def test_view_requires_set_and_independent_readback(tmp_path, monkeypatch):
    root, view, backend, actions, _ = prepare(tmp_path, monkeypatch, 'excel.display_formulas')
    assert len(view['goal']['conditions']) == 2
    stages.execute(root, backend, pause_after_step=True)
    assert not stages.load(root)['information_results']
    stages.execute(root, Backend(tmp_path, backend.candidate))
    assert actions == ['set', 'readback']
    assert stages.load(root)['information_results'][0]['value'] is True


def test_arbitrary_capability_and_dropped_phase_rejected(tmp_path):
    candidate, _ = fixture_candidate(tmp_path)
    conditions = info.conditions(candidate)
    with pytest.raises(ComputerError):
        task.validate_goal({'schema': 1, 'instruction': 'capture', 'conditions': conditions[:1], 'max_steps': 3})
    changed = deepcopy(candidate)
    changed['source']['capability_id'] = 'Application.Run'
    with pytest.raises(ComputerError):
        info.conditions(changed)


def test_registration_removed_or_source_changed_fails_closed(tmp_path):
    candidate, _ = fixture_candidate(tmp_path)
    record = Path(candidate['source']['root']) / 'native-result.json'
    original = record.read_bytes()
    raw = json.loads(original)
    raw['result']['registered'] = []
    record.write_text(json.dumps(raw), encoding='utf-8')
    with pytest.raises(ComputerError):
        info.conditions(candidate)


def test_boolean_contract_rejects_text_commands_and_panel_false(tmp_path):
    candidate, _ = fixture_candidate(tmp_path)
    for desired in ('true', 'ExecuteMso', False):
        with pytest.raises(ComputerError):
            info.conditions(candidate, desired)


def test_information_stage_required(tmp_path):
    candidate, _ = fixture_candidate(tmp_path)
    with pytest.raises(ComputerError, match='office_information_stage_required'):
        task.create(tmp_path, {'schema': 1, 'instruction': 'read',
                              'conditions': info.conditions(candidate), 'max_steps': 3})


@pytest.mark.parametrize('change', ['document', 'source', 'value', 'phase'])
def test_capture_requires_bound_actual_value_and_source(tmp_path, change):
    candidate, proof = fixture_candidate(tmp_path)
    condition = info.conditions(candidate)[1]
    token, _ = info.decode(condition['selector'], condition['value'])
    raw = {'window': WINDOW, 'document': proof['document'], 'capability_id': 'word.statistics',
           'phase': 'capture', 'verified': True, 'resource': {'hwnd': 30},
           'source': 'bound native panel text', 'value': native_capture_value()}
    raw.update(adapter=info.provider_binding(), scope=proof['scope'])
    raw[change] = {'path': 'C:/other.docx'} if change == 'document' else '' if change == 'source' else None
    with pytest.raises(ComputerError):
        info._verify_raw(token, proof, raw)


def test_boolean_actual_state_must_equal_reviewed_desired_value(tmp_path):
    candidate, proof = fixture_candidate(tmp_path, 'excel.display_formulas')
    condition = info.conditions(candidate, False)[1]
    token, _ = info.decode(condition['selector'], condition['value'])
    raw = {'window': WINDOW, 'document': proof['document'], 'capability_id': 'excel.display_formulas',
           'phase': 'readback', 'verified': True, 'resource': proof['view_binding'],
           'source': 'ActiveWindow.DisplayFormulas', 'value': True}
    raw['adapter'] = info.provider_binding()
    with pytest.raises(ComputerError):
        info._verify_raw(token, proof, raw)


def test_same_boolean_on_another_sheet_does_not_complete(tmp_path):
    candidate, proof = fixture_candidate(tmp_path, 'excel.display_formulas')
    condition = info.conditions(candidate)[1]
    token, _ = info.decode(condition['selector'], condition['value'])
    raw = {'window': WINDOW, 'document': proof['document'], 'capability_id': 'excel.display_formulas',
           'phase': 'readback', 'verified': True, 'resource': {**proof['view_binding'], 'sheet_name': 'Other'},
           'source': 'ActiveWindow.DisplayFormulas', 'value': True}
    raw['adapter'] = info.provider_binding()
    with pytest.raises(ComputerError):
        info._verify_raw(token, proof, raw)


@pytest.mark.parametrize('mutation', ['desired', 'binding', 'phase', 'resource', 'adapter', 'dispatch'])
def test_tampered_request_is_rejected_before_any_native_intent(tmp_path, monkeypatch, mutation):
    root, _, backend, actions, failure = prepare(tmp_path, monkeypatch, 'excel.display_formulas')
    failure['mutation'] = mutation
    stages.execute(root, backend)
    view = stages.load(root)
    assert view['summary']['state'] == 'failed' and not actions
    assert not list(Path(view['task_root']).glob('attempts/*/operations/*/native-intent.json'))


@pytest.mark.parametrize('reason', sorted(info.OPTIONAL_DISCOVERY_REJECTIONS))
def test_optional_known_discovery_rejection_omits_only_candidate(tmp_path, monkeypatch, reason):
    def reject(*args, **kwargs):
        raise ComputerError(reason)
    monkeypatch.setattr(host, 'probe_supervised', reject)
    backend = type('Backend', (), {'parent': tmp_path})()
    assert info.information_options(backend, WINDOW, stop=lambda: False) == []
    records = list(tmp_path.glob('information-discover-*/optional-discovery.json'))
    assert len(records) == 1 and json.loads(records[0].read_text())['code'] == reason


@pytest.mark.parametrize('reason', ['office_information_document_changed', 'office_information_scope_changed',
                                   'office_information_timeout', 'office_information_cancelled', 'unknown_failure'])
def test_optional_discovery_does_not_swallow_integrity_unknown_or_cancel(tmp_path, monkeypatch, reason):
    def reject(*args, **kwargs):
        raise ComputerError(reason)
    monkeypatch.setattr(host, 'probe_supervised', reject)
    backend = type('Backend', (), {'parent': tmp_path})()
    with pytest.raises(ComputerError, match=reason):
        info.information_options(backend, WINDOW, stop=lambda: False)
    assert not list(tmp_path.glob('information-discover-*/optional-discovery.json'))


@pytest.mark.parametrize('reason', ['office_information_document_unsaved', 'office_information_selection_not_collapsed'])
def test_optional_discovery_keeps_existing_wps_find_planning(tmp_path, monkeypatch, reason):
    from agent_service import windows_visual_proposal as proposals

    def reject(*args, **kwargs):
        raise ComputerError(reason)

    class OrdinaryBackend(AutoWindowsBackend):
        def observe(self, window, *, stop):
            return observed()

    class FindClient:
        def complete(self, system, wire, **kwargs):
            rows = json.loads(wire)['windows'][0]['candidates']
            future = next(row for row in rows if row.get('future_find'))
            return {'conditions': [{'id': future['id'], 'state': 'value',
                                    'value': '既有查找草稿', 'retain': False}]}

    monkeypatch.setattr(host, 'probe_supervised', reject)
    result = proposals.propose('将查找内容设为既有查找草稿', [observed()],
                               OrdinaryBackend(tmp_path), FindClient(), task_base=tmp_path)
    assert result['goal']['conditions'][0]['value'] == '既有查找草稿'
    assert result['goal']['conditions'][0]['selector']['type'] == 'ComboBox'
    assert len(list(tmp_path.glob('information-discover-*/optional-discovery.json'))) == 1


def test_semantic_adapter_version_cannot_silently_upgrade_existing_source(tmp_path, monkeypatch):
    candidate, _ = fixture_candidate(tmp_path)
    changed = {**info.provider_binding(), 'version': 3}
    monkeypatch.setattr(info, 'provider_binding', lambda: changed)
    with pytest.raises(ComputerError):
        info.verify_candidate(candidate, current=True)


def test_native_statistics_and_checkbox_schema_crosses_core_contract(tmp_path):
    candidate, proof = fixture_candidate(tmp_path)
    condition = info.conditions(candidate)[1]
    token, _ = info.decode(condition['selector'], condition['value'])
    value = native_capture_value()
    raw = {'window': WINDOW, 'document': proof['document'], 'capability_id': 'word.statistics',
           'phase': 'capture', 'verified': True, 'resource': {'hwnd': 30},
           'source': 'native_UIA_exact_owned_panel_static_text_and_scope_two_reads',
           'value': value, 'scope': proof['scope'], 'adapter': info.provider_binding()}
    info._verify_raw(token, proof, raw)
    assert value['statistics']['words'] == 21
    assert value['statistics_scope']['include_textboxes_footnotes_endnotes'] is False


def changed_current_adapter(monkeypatch):
    changed = deepcopy(info.provider_binding())
    changed['implementation']['office_information_native.py'] = 'b' * 64
    monkeypatch.setattr(info, 'provider_binding', lambda: changed)


def test_completed_information_history_survives_implementation_change_without_observation(tmp_path, monkeypatch):
    root, _, backend, actions, _ = prepare(tmp_path, monkeypatch)
    stages.execute(root, backend)
    child = stages.load(root)['task_root']
    inventory = task._inventory(Path(child))
    changed_current_adapter(monkeypatch)
    loaded = stages.load(root)
    assert loaded['summary']['state'] == 'verified'
    assert loaded['information_results'][0]['value']['statistics']['words'] == 21
    assert stages.execute(root, Backend(tmp_path, backend.candidate))['required_information_verified']
    assert actions == ['open', 'capture', 'close'] and task._inventory(Path(child)) == inventory
    with pytest.raises(ComputerError, match='office_information_adapter_changed'):
        task.run(child, Backend(tmp_path, backend.candidate))
    assert task._inventory(Path(child)) == inventory


def test_paused_old_implementation_is_readable_but_cannot_dispatch(tmp_path, monkeypatch):
    root, _, backend, actions, _ = prepare(tmp_path, monkeypatch)
    stages.execute(root, backend, pause_after_step=True)
    stages.execute(root, backend, pause_after_step=True)
    child = stages.load(root)['task_root']
    inventory = task._inventory(Path(child))
    changed_current_adapter(monkeypatch)
    loaded = stages.load(root)
    assert loaded['summary']['state'] == 'paused' and loaded['summary']['remaining'] == ['target_3']
    assert not loaded['summary']['eligible'] and not loaded['summary']['resumable']
    assert loaded['information_results'][0]['value']['statistics']['words'] == 21
    with pytest.raises(ComputerError, match='office_information_adapter_changed'):
        stages.execute(root, Backend(tmp_path, backend.candidate))
    assert actions == ['open', 'capture'] and task._inventory(Path(child)) == inventory


def test_unknown_history_keeps_unknown_after_implementation_change(tmp_path, monkeypatch):
    root, _, backend, actions, failure = prepare(tmp_path, monkeypatch, 'excel.display_formulas')
    failure['phase'] = 'set'
    stages.execute(root, backend)
    changed_current_adapter(monkeypatch)
    loaded = stages.load(root)
    assert loaded['summary']['state'] == 'unknown'
    with pytest.raises(ComputerError, match='windows_unknown_requires_review'):
        stages.execute(root, Backend(tmp_path, backend.candidate))
    assert actions == ['set']


def test_version_one_completed_word_remains_readable_under_version_two(tmp_path, monkeypatch):
    old_adapter = {**info.provider_binding(), 'version': 1}
    with monkeypatch.context() as old:
        old.setattr(info, 'provider_binding', lambda: old_adapter)
        root, _, backend, actions, _ = prepare(tmp_path, old)
        stages.execute(root, backend)
    loaded = stages.load(root)
    assert loaded['summary']['state'] == 'verified'
    assert loaded['information_results'][0]['value']['statistics']['words'] == 21
    assert actions == ['open', 'capture', 'close']
    with pytest.raises(ComputerError, match='office_information_adapter_changed'):
        task.run(loaded['task_root'], Backend(tmp_path, backend.candidate))


@pytest.mark.parametrize('mutation', ['actual_saved', 'before_saved', 'snapshot', 'semantics', 'missing'])
def test_view_effect_rejects_unproven_dirty_state(tmp_path, mutation):
    candidate, proof = fixture_candidate(tmp_path, 'excel.display_formulas')
    condition = info.conditions(candidate)[0]
    token, _ = info.decode(condition['selector'], condition['value'])
    effect = {'property': 'DisplayFormulas', 'before': {'value': False, 'saved': True},
              'after': {'value': True, 'saved': False}, 'semantic_snapshot_sha': proof['semantic_snapshot_sha'],
              'input_epoch': 100, 'document_unchanged': True, 'semantics_unchanged': True}
    raw = {'window': WINDOW, 'document': proof['document'], 'adapter': info.provider_binding(),
           'capability_id': 'excel.display_formulas', 'phase': 'set', 'verified': True,
           'resource': proof['view_binding'], 'source': 'bound view and semantic snapshot',
           'value': True, 'actual_saved': False, 'view_effect': effect}
    if mutation == 'actual_saved': raw['actual_saved'] = True
    elif mutation == 'before_saved': effect['before']['saved'] = False
    elif mutation == 'snapshot': effect['semantic_snapshot_sha'] = 'f' * 64
    elif mutation == 'semantics': effect['semantics_unchanged'] = False
    elif mutation == 'missing': raw.pop('view_effect')
    with pytest.raises(ComputerError):
        info._verify_raw(token, proof, raw)


def test_readback_cannot_replace_original_set_view_effect(tmp_path, monkeypatch):
    root, _, backend, actions, failure = prepare(tmp_path, monkeypatch, 'excel.display_formulas')
    failure['changed_readback_effect'] = True
    stages.execute(root, backend)
    loaded = stages.load(root)
    assert loaded['summary']['state'] == 'unknown'
    assert loaded['summary']['completed'] == ['target_1']
    assert actions == ['set', 'readback'] and not loaded['information_results']
