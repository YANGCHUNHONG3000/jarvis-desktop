"""Safety contracts for the registered Office information discovery surface."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service.computer import ComputerError
from agent_service import office_information_native as native


class TypeInfo:
    def __init__(self, records):
        self.records = records

    def GetTypeAttr(self):
        # pywin32 omits reserved/schema from TYPEATTR: cFuncs is index SIX.
        return ('guid', 0, 0, 0, 0, 4, len(self.records), 0, 0)

    def GetFuncDesc(self, index):
        name, member, kind, parameters = self.records[index]
        return (member, (), (None,) * parameters, 0, kind, 0, 0)

    def GetNames(self, member):
        return (next(row[0] for row in self.records if row[1] == member),)


class Pointer:
    def __init__(self, records=(), value=None):
        self.records, self.value, self.calls = records, value, []

    def GetTypeInfo(self, index):
        return TypeInfo(self.records)

    def Invoke(self, *args):
        self.calls.append(args)
        return self.value


def test_metadata_uses_actual_pywin32_typeattr_shape_and_never_invokes():
    pointer = Pointer([('DisplayFormulas', 644, 2, 0),
                       ('DisplayFormulas', 644, 4, 1), ('Dangerous', 9, 1, 0)])
    metadata = native._metadata(pointer, ('DisplayFormulas',), lambda: None)
    assert metadata['function_count'] == 3
    assert metadata['members'] == {'DisplayFormulas': [
        {'dispid': 644, 'invkind': 2, 'parameters': 0, 'optional': 0},
        {'dispid': 644, 'invkind': 4, 'parameters': 1, 'optional': 0}]}
    assert pointer.calls == []


def test_read_uses_only_verified_zero_argument_propertyget():
    pointer = Pointer([('DisplayFormulas', 644, 2, 0),
                       ('DisplayFormulas', 644, 4, 1)], value=False)
    metadata = native._metadata(pointer, ('DisplayFormulas',), lambda: None)
    assert native._property(pointer, metadata, 'DisplayFormulas', lambda: None) is False
    assert pointer.calls == [(644, 0, 2, 1)]


@pytest.mark.parametrize('records', [[], [('Show', 1, 1, 0)],
    [('Item', 1, 2, 1)], [('Name', 1, 2, 0), ('Name', 2, 2, 0)]])
def test_unsupported_method_parameterized_or_ambiguous_getter_refused(records):
    pointer = Pointer(records)
    name = records[0][0] if records else 'Absent'
    metadata = native._metadata(pointer, (name,), lambda: None)
    with pytest.raises(ComputerError, match='getter_unavailable'):
        native._property(pointer, metadata, name, lambda: None)
    assert pointer.calls == []


def test_no_typeinfo_name_resolution_does_not_authorize_invocation():
    class NoTypeInfo(Pointer):
        def GetTypeInfo(self, index):
            raise RuntimeError('unsupported')

        def GetIDsOfNames(self, lcid, name):
            return 42

    pointer = NoTypeInfo()
    metadata = native._metadata(pointer, ('Show',), lambda: None)
    assert metadata['members']['Show'] == {'dispid': 42, 'signature_verified': False}
    with pytest.raises(ComputerError, match='signature_unavailable'):
        native._property(pointer, metadata, 'Show', lambda: None)
    assert pointer.calls == []


def test_cancellation_not_swallowed_as_missing_typeinfo():
    pointer = Pointer()

    def stop():
        raise ComputerError('cancelled')

    with pytest.raises(ComputerError, match='cancelled'):
        native._metadata(pointer, ('Show',), stop)


def setup_probe(monkeypatch, *, saved=True, changed=False):
    from agent_service import computer_uia as uia
    from agent_service import windows_file_dialog as files
    from agent_service import windows_workbook_binding as books
    window = {'class_name': 'XLMAIN', 'hwnd': 7}
    active_pointer = Pointer([('DisplayFormulas', 644, 2, 0),
                              ('DisplayFormulas', 644, 4, 1)], False)
    app_pointer = Pointer([('ActiveWindow', 759, 2, 0)], active_pointer)
    app = SimpleNamespace(pointer=app_pointer)
    document = SimpleNamespace(pointer=Pointer(), FullName='document.xlsx')
    monkeypatch.setattr(uia, '_recheck', lambda window: deepcopy(window))
    monkeypatch.setattr(books, '_workbook_application', lambda window, check: (document, app, None))
    monkeypatch.setattr(books, '_handles', lambda book, app, window: (17,))
    monkeypatch.setattr(native, '_view_binding', lambda *args, **kwargs:
                        {'hwnd': 17, 'sheet_name': 'Data',
                         'sheet_code_name': '', 'sheet_index': 1})
    statuses = []

    def bound(window, path, check):
        status = {'active': True, 'saved': saved, 'read_only': False}
        if changed and statuses:
            status['read_only'] = True
        statuses.append(status)
        return document, status

    monkeypatch.setattr(files, 'bound_document', bound)
    monkeypatch.setattr(native, '_file_facts', lambda path: {'path': 'document.xlsx', 'sha256': 'abc'})
    monkeypatch.setattr(native, '_workbook_semantics', lambda *args: {'schema': 1, 'sheets': []})
    return window, app_pointer, active_pointer


def test_probe_binds_document_twice_and_reads_registered_boolean(monkeypatch):
    window, app, active = setup_probe(monkeypatch)
    result = native.probe(window)
    assert result['effects'] == 'none'
    assert result['values'] == {'display_formulas': False}
    assert result['registered'] == ['excel.display_formulas']
    assert app.calls == [(759, 0, 2, 1)]
    assert active.calls == [(644, 0, 2, 1)]


def test_unsaved_document_refused_before_information_access(monkeypatch):
    window, app, active = setup_probe(monkeypatch, saved=False)
    with pytest.raises(ComputerError, match='document_unsaved'):
        native.probe(window)
    assert app.calls == active.calls == []


def test_midprobe_document_status_change_rejects_result(monkeypatch):
    window, _, _ = setup_probe(monkeypatch, changed=True)
    with pytest.raises(ComputerError, match='document_changed'):
        native.probe(window)


@pytest.mark.parametrize('timeout', [0, -1, 61, True, float('nan'), float('inf')])
def test_host_invalid_deadline_does_not_spawn_or_write(tmp_path, timeout):
    from agent_service.office_information_host import probe_supervised
    with pytest.raises(ComputerError, match='deadline_invalid'):
        probe_supervised({}, tmp_path, timeout=timeout)
    assert list(tmp_path.iterdir()) == []


def test_unknown_feature_refused_before_window_access(tmp_path):
    with pytest.raises(ComputerError, match='feature_unsupported'):
        native.open_panel({}, {}, 'delete_document', tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_existing_owned_window_blocks_before_com_and_intent(monkeypatch, tmp_path):
    from agent_service import computer_uia as uia
    monkeypatch.setattr(uia, '_recheck', lambda value: {'class_name': 'OpusApp'})
    monkeypatch.setattr(native, 'owned_windows', lambda value: [{'hwnd': 99}])
    with pytest.raises(ComputerError, match='existing_dialog'):
        native.open_panel({}, {}, 'statistics', tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_changed_source_does_not_execute_or_create_intent(monkeypatch, tmp_path):
    from agent_service import computer_uia as uia
    from agent_service import windows_file_dialog as files
    monkeypatch.setattr(uia, '_recheck', lambda value: {'class_name': 'OpusApp'})
    monkeypatch.setattr(native, 'owned_windows', lambda value: [])
    document = SimpleNamespace(FullName='source.docx')
    monkeypatch.setattr(files, '_document_application', lambda *args: (document, None))
    monkeypatch.setattr(files, 'bound_document', lambda *args:
                        (document, {'active': True, 'saved': True, 'read_only': False}))
    monkeypatch.setattr(native, '_file_facts', lambda path: {'path': path, 'sha256': 'new'})
    with pytest.raises(ComputerError, match='document_changed'):
        native.open_panel({}, {'sha256': 'old'}, 'statistics', tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_unverified_method_never_invoked():
    pointer = Pointer([('ExecuteMso', 5, 2, 1)])
    metadata = native._metadata(pointer, ('ExecuteMso',), lambda: None)
    with pytest.raises(ComputerError, match='method_unavailable'):
        native._method(pointer, metadata, 'ExecuteMso', ('WordCount',), lambda: None)
    assert pointer.calls == []


@pytest.mark.parametrize('text,expected', [
    (['页数：3', '字数：267', '段落数：100'], {'pages': 3, 'words': 267, 'paragraphs': 100}),
    (['Pages', '3', 'Words', '1,234'], {'pages': 3, 'words': 1234}),
])
def test_statistics_reads_actual_labels_and_numbers(text, expected):
    assert native._statistics(text) == {'statistics': expected, 'visible_text': text}


@pytest.mark.parametrize('text,code', [
    (['字数：267'], 'unreadable'),
    (['字数：267', '字数：268', '页数：3'], 'ambiguous'),
    (['页数：3', '字数：unknown'], 'unreadable'),
    (['Word Count', '267'], 'unreadable'),
])
def test_statistics_refuses_missing_ambiguous_or_unlabeled_counts(text, code):
    with pytest.raises(ComputerError, match=code):
        native._statistics(text)


def test_atomic_publication_never_exposes_partial_record(tmp_path):
    target = tmp_path / 'result.json'
    native._atomic_write_new(target, {'state': 'opened'})
    assert target.read_text(encoding='utf-8') == '{"state": "opened"}'
    assert not target.with_name(target.name + '.pending').exists()
    with pytest.raises(ComputerError, match='record_exists'):
        native._atomic_write_new(target, {'state': 'changed'})
    assert 'opened' in target.read_text(encoding='utf-8')


@pytest.mark.parametrize('capability,phase,desired', [
    ('unknown', 'open', True), ('word.statistics', 'set', True),
    ('excel.display_formulas', 'close', True),
    ('excel.display_formulas', 'set', 1), ('word.statistics', 'capture', 'yes')])
def test_phase_rejects_unregistered_operations_before_native_access(tmp_path, capability, phase, desired):
    request = {'operation': 'information', 'capability_id': capability,
               'phase': phase, 'desired': desired}
    with pytest.raises(ComputerError, match='request_invalid'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_modal_binding_refuses_other_com_errors(monkeypatch):
    from agent_service import computer_uia as uia, windows_file_dialog as files
    monkeypatch.setattr(uia, '_recheck', lambda window: window)
    def changed(*args):
        raise ComputerError('windows_document_not_active')
    monkeypatch.setattr(files, 'bound_document', changed)
    request = {'window': {'class_name': 'OpusApp'}, 'modal_lease': {},
               'binding': {'window': {'class_name': 'OpusApp'},
                           'document': {'path': 'source.docx', 'saved': True}}}
    with pytest.raises(ComputerError, match='document_unreadable'):
        native._verify_binding(request, lambda: None)


def test_fresh_binding_rejects_bytes_or_flags_change(monkeypatch):
    from agent_service import computer_uia as uia, windows_file_dialog as files
    window = {'class_name': 'OpusApp'}
    monkeypatch.setattr(uia, '_recheck', lambda value: value)
    monkeypatch.setattr(files, 'bound_document', lambda *args:
                        (object(), {'active': True, 'saved': True, 'read_only': False}))
    monkeypatch.setattr(native, '_file_facts', lambda path: {'path': path, 'sha256': 'new'})
    request = {'window': window, 'binding': {'window': window,
               'document': {'path': 'source.docx', 'sha256': 'old',
                            'active': True, 'saved': True, 'read_only': False}}}
    with pytest.raises(ComputerError, match='document_changed'):
        native._verify_binding(request, lambda: None)


def test_previous_phase_resource_requires_immutable_disk_outcome(tmp_path, monkeypatch):
    from agent_service import office_information as contract
    monkeypatch.setattr(contract, "verify_information_resource", lambda request: request["resource"]["result"])
    from agent_service.computer import write_new, digest
    window, document = {'hwnd': 7}, {'path': 'source.docx'}
    prior = {'window': window, 'document': document, 'phase': 'open',
             'verified': True, 'capability_id': 'word.statistics', 'resource': {'hwnd': 9}}
    after = {'observation': {'information': {'raw': prior}}}
    write_new(tmp_path / 'information-after.json', after)
    write_new(tmp_path / 'native-outcome.json', {'ok': True, 'result': dict(prior, phase='capture')})
    request = {'window': window, 'binding': {'document': document},
               'capability_id': 'word.statistics', 'resource': {
                   'root': str(tmp_path), 'sha256': digest(after), 'result': prior}}
    with pytest.raises(ComputerError, match='resource_invalid'):
        native._resource(request)


def test_open_worker_late_output_is_outside_sealed_operation(monkeypatch, tmp_path):
    import io
    import json
    from agent_service import office_information_host as host
    from agent_service.computer import write_new, read_record
    import run_jarvis_desktop
    published = tmp_path / 'task' / 'attempts' / 'one' / 'operations' / 'open'
    published.mkdir(parents=True)
    monkeypatch.setattr(host, 'ROOT', tmp_path)
    monkeypatch.setattr(run_jarvis_desktop, 'desktop_python', lambda: 'python')
    observed = {}

    class Process:
        def __init__(self, args, **kwargs):
            self.stdin = io.BytesIO()
            self.live = Path(args[args.index('--worker') + 1])
            observed['live'] = self.live
            request = read_record(self.live / 'native-request.json')
            publication = read_record(self.live / 'native-publication.json')
            write_new(Path(publication['directory']) / 'native-intent.json', {
                'request_sha': publication['request_sha'], 'scope': {
                    'kind': 'whole_document', 'selection': {'collapsed': True}}})
            write_new(self.live / 'native-worker.json', {'pid': 1, 'created': 'time'})
            write_new(self.live / 'native-open-result.json', {'state': 'opened', 'panel': {'hwnd': 9}})
        def poll(self):
            return None
        def wait(self):
            # Model the original blocked COM returning after panel closure.
            write_new(self.live / 'native-result.json', {'late': True})
            return 0

    monkeypatch.setattr(host.subprocess, 'Popen', Process)
    request = {'operation': 'information', 'window': {'hwnd': 7}, 'adapter': {},
               'binding': {'document': {'path': 'source.docx'}},
               'capability_id': 'word.statistics', 'phase': 'open',
               'desired': True, 'resource': None}
    result = host.information_supervised(request, published)
    assert result['resource'] == {'hwnd': 9}
    assert published not in observed['live'].parents
    assert not (published / 'native-result.json').exists()
    assert read_record(published / 'native-outcome.json') == {'ok': True, 'result': result}


def view_phase(monkeypatch, tmp_path, *, initial=False, phase='set', switch_view=False, interrupted=False):
    from agent_service import windows_access as access, windows_workbook_binding as books
    from agent_service import office_information as contract
    monkeypatch.setattr(contract, 'verify_information_dispatch', lambda *args: {})
    state = {'value': initial, 'writes': 0, 'view_reads': 0}

    class View(Pointer):
        def Invoke(self, member, lcid, kind, result, *args):
            if kind == 4:
                state['writes'] += 1
                state['value'] = args[0]
                return None
            return state['value']

    view = View([('DisplayFormulas', 644, 2, 0), ('DisplayFormulas', 644, 4, 1)])
    app = SimpleNamespace(pointer=Pointer([('ActiveWindow', 759, 2, 0)], view))
    document = SimpleNamespace(Application=app)
    window = {'class_name': 'XLMAIN', 'hwnd': 7}
    view_binding = {'hwnd': 17, 'sheet_name': 'Data', 'sheet_index': 1, 'sheet_code_name': ''}
    request = {'operation': 'information', 'window': window, 'adapter': {}, 'capability_id': 'excel.display_formulas',
               'phase': phase, 'desired': True, 'resource': None,
               'binding': {'window': window, 'document': {'path': 'source.xlsx'},
                           'registered': ['excel.display_formulas'], 'view_binding': view_binding,
                           'values': {'display_formulas': initial if phase == 'set' else False},
                           'workbook_semantics': {'schema': 1, 'sheets': []},
                           'semantic_snapshot_sha': native.digest({'schema': 1, 'sheets': []})}}
    monkeypatch.setattr(native, '_verify_binding', lambda *args, **kwargs: (window, document))
    monkeypatch.setattr(native, 'owned_windows', lambda *args: [])
    monkeypatch.setattr(books, '_handles', lambda *args: (17,))
    epochs = iter([1, 2] if interrupted else [1] * 20)
    monkeypatch.setattr(access, '_input_epoch', lambda: next(epochs))

    def binding(*args, **kwargs):
        state['view_reads'] += 1
        return dict(view_binding, sheet_index=2) if switch_view and state['view_reads'] > 1 else view_binding
    monkeypatch.setattr(native, '_view_binding', binding)
    monkeypatch.setattr(native, '_resource', lambda *args:
                        {'phase': 'set', 'resource': view_binding, 'view_effect': {
                            'property': 'DisplayFormulas', 'before': {'value': False, 'saved': True},
                            'after': {'value': True, 'saved': True},
                            'semantic_snapshot_sha': request['binding']['semantic_snapshot_sha'],
                            'input_epoch': 1, 'document_unchanged': True, 'semantics_unchanged': True}})
    monkeypatch.setattr(native, '_workbook_semantics', lambda *args: request['binding']['workbook_semantics'])
    from agent_service import windows_file_dialog as files
    monkeypatch.setattr(files, 'document_status', lambda *args: {'active': True, 'read_only': False, 'saved': True})
    return request, state


def test_boolean_set_uses_one_typed_put_and_records_actual_state(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path)
    result = native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == result['dispatch_count'] == 1
    assert result['value'] is True
    assert result['resource'] == request['binding']['view_binding']
    assert (tmp_path / 'native-intent.json').exists()


def test_already_satisfied_view_does_not_dispatch_put(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path, initial=True)
    result = native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == result['dispatch_count'] == 0
    assert result['value'] is True


def test_sheet_change_before_put_stops_without_mutation(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path, switch_view=True)
    with pytest.raises(ComputerError, match='view_changed'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 0


def test_user_interruption_before_put_stops_without_intent(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path, interrupted=True)
    with pytest.raises(ComputerError, match='user_interrupted'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 0
    assert not (tmp_path / 'native-intent.json').exists()


def test_readback_reads_actual_value_without_replaying_set(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path, initial=True, phase='readback')
    result = native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 0
    assert result['value'] is True


def test_readback_disagrees_with_desired_and_does_not_correct_it(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path, initial=False, phase='readback')
    with pytest.raises(ComputerError, match='view_unverified'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 0


def selection_app(monkeypatch, *, start=0, end=0, name='source.docx', changed=False):
    from agent_service import windows_file_dialog as files
    monkeypatch.setattr(files, '_local_path', lambda value: Path(value))
    calls = []

    class ReadObject(Pointer):
        def __init__(self, values):
            self.values = values
            super().__init__([(key, index, 2, 0) for index, key in enumerate(values)])
        def Invoke(self, member, lcid, kind, result, *args):
            calls.append((kind, args))
            value = self.values[list(self.values)[member]]
            return value() if callable(value) else value

    document = ReadObject({'FullName': name})
    starts = iter([start, start + 1])
    ends = iter([end, end + 1])
    selected_range = ReadObject({'Start': (lambda: next(starts)) if changed else start,
                                'End': (lambda: next(ends)) if changed else end,
                                'Document': document})
    selection = ReadObject({'Range': selected_range})
    app = SimpleNamespace(pointer=ReadObject({'Selection': selection}))
    return app, calls


def test_scope_proves_collapsed_selection_on_exact_document_only_by_propertyget(monkeypatch):
    app, calls = selection_app(monkeypatch, start=6, end=6)
    scope = native._selection_scope(app, 'source.docx', lambda: None)
    assert scope['kind'] == 'whole_document'
    assert scope['selection'] == {'start': 6, 'end': 6, 'collapsed': True}
    assert all(kind == 2 and args == () for kind, args in calls)


@pytest.mark.parametrize('start,end', [(0, 5), (3, 4), (-1, 0), (2, 1), (True, True)])
def test_scope_refuses_selection_or_invalid_positions(monkeypatch, start, end):
    app, calls = selection_app(monkeypatch, start=start, end=end)
    with pytest.raises(ComputerError, match='scope_invalid|selection_not_collapsed'):
        native._selection_scope(app, 'source.docx', lambda: None)
    assert all(kind == 2 for kind, args in calls)


def test_scope_refuses_range_from_another_document(monkeypatch):
    app, _ = selection_app(monkeypatch, name='other.docx')
    with pytest.raises(ComputerError, match='scope_invalid'):
        native._selection_scope(app, 'source.docx', lambda: None)


def test_scope_refuses_selection_changed_between_reads(monkeypatch):
    app, _ = selection_app(monkeypatch, changed=True)
    with pytest.raises(ComputerError, match='scope_changed'):
        native._selection_scope(app, 'source.docx', lambda: None)


@pytest.mark.parametrize('checked', [False, True, 0, 1])
def test_statistics_scope_records_actual_checkbox_toggle_state(checked):
    observed = {'controls': [{'type': 'CheckBox', 'visible': True,
        'name': '包括文本框、脚注和尾注(C)', 'checked': checked, 'id': 'scope', 'runtime_id': [42, 1]}]}
    scope = native._statistics_checkbox(observed)
    assert scope['include_textboxes_footnotes_endnotes'] is bool(checked)
    assert scope['checkbox']['checked'] == checked


@pytest.mark.parametrize('checked', [None, 2, '1'])
def test_statistics_scope_unknown_toggle_state_refused(checked):
    observed = {'controls': [{'type': 'CheckBox', 'visible': True,
        'name': '包括文本框、脚注和尾注', 'checked': checked}]}
    with pytest.raises(ComputerError, match='scope_unreadable'):
        native._statistics_checkbox(observed)


@pytest.mark.parametrize('controls', [[],
    [{'type': 'Text', 'visible': True, 'name': '包括文本框、脚注和尾注', 'checked': 1}],
    [{'type': 'CheckBox', 'visible': False, 'name': '包括文本框、脚注和尾注', 'checked': 1}],
    [{'type': 'CheckBox', 'visible': True, 'name': '包括文本框、脚注和尾注', 'checked': 1}] * 2])
def test_statistics_scope_missing_hidden_or_ambiguous_checkbox_refused(controls):
    with pytest.raises(ComputerError, match='scope_unreadable'):
        native._statistics_checkbox({'controls': controls})


def test_capture_scope_change_between_snapshots_refuses_values(monkeypatch):
    from agent_service import windows_access as access
    first = {'truncated': False, 'controls': [
        {'type': 'Text', 'visible': True, 'name': '字数：267'},
        {'type': 'Text', 'visible': True, 'name': '页数：3'},
        {'type': 'CheckBox', 'visible': True, 'name': '包括文本框、脚注和尾注',
         'checked': 1, 'id': 'scope', 'runtime_id': [42, 7]}]}
    second = deepcopy(first)
    second['controls'][-1]['checked'] = 0
    snapshots = iter([first, second])
    monkeypatch.setattr(access, '_tree', lambda *args, **kwargs: (next(snapshots), {}))
    with pytest.raises(ComputerError, match='scope_changed'):
        native._panel_text({}, lambda: None, with_scope=True)


@pytest.mark.parametrize('field,replacement', [
    ('desired', False), ('binding', {'document': {'path': 'other.xlsx'}}),
    ('phase', 'readback'), ('resource', {'root': 'different'})])
def test_parent_digest_rejects_modified_semantic_request_before_worker_dispatch(tmp_path, field, replacement):
    from agent_service.office_information_host import _verify_request_expectation
    from agent_service.computer import digest
    approved = {'operation': 'information', 'window': {'hwnd': 7},
        'capability_id': 'excel.display_formulas', 'phase': 'set', 'desired': True,
        'binding': {'document': {'path': 'source.xlsx'}}, 'resource': None}
    changed = deepcopy(approved)
    changed[field] = replacement
    with pytest.raises(ComputerError, match='request_changed'):
        _verify_request_expectation(changed, digest(approved))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('field,replacement', [
    ('desired', False), ('binding', {'document': {'path': 'other.xlsx'}}),
    ('phase', 'readback'), ('resource', {'root': 'different'})])
def test_native_dispatch_guard_rejects_before_live_binding_or_native_intent(monkeypatch, tmp_path, field, replacement):
    from agent_service import office_information as contract, windows_access as access
    approved = {'operation': 'information', 'window': {'hwnd': 7}, 'adapter': {},
        'capability_id': 'excel.display_formulas', 'phase': 'set', 'desired': True,
        'binding': {'document': {'path': 'source.xlsx'}}, 'resource': None}
    changed = deepcopy(approved)
    changed[field] = replacement
    called = []

    def verify(request, root):
        called.append(root)
        if request != approved:
            raise ComputerError('unapproved_request')

    def forbidden(*args, **kwargs):
        raise AssertionError('Native observation/COM occurred before the approval guard')

    monkeypatch.setattr(contract, 'verify_information_dispatch', verify)
    monkeypatch.setattr(native, '_verify_binding', forbidden)
    monkeypatch.setattr(access, '_input_epoch', forbidden)
    with pytest.raises(ComputerError, match='unapproved_request'):
        native.information_phase(changed, tmp_path, operation_root=tmp_path)
    assert called == [tmp_path]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('payload', [b'', b'1', b'1' + b'0' * 63,
    b'0' + b'0' * 64, b'1' + b'G' * 64])
def test_truncated_or_invalid_digest_handshake_refused(payload):
    import io
    from agent_service.office_information_host import _read_handshake
    with pytest.raises(ComputerError, match='handshake_invalid'):
        _read_handshake(io.BytesIO(payload))


def test_handshake_consumes_complete_digest_before_parent_watcher():
    import io
    from agent_service.office_information_host import _read_handshake
    pipe = io.BytesIO(b'1' + b'a' * 64 + b'parent-liveness')
    assert _read_handshake(pipe) == 'a' * 64
    assert pipe.read() == b'parent-liveness'


@pytest.mark.parametrize('reason', ['office_information_document_unsaved',
    'office_information_selection_not_collapsed'])
def test_optional_discovery_persists_explicit_inapplicability(monkeypatch, reason):
    from agent_service import office_information_host as host, computer_uia as uia
    def unsupported(*args):
        raise ComputerError(reason)
    window = {'hwnd': 7}
    monkeypatch.setattr(native, 'probe', unsupported)
    monkeypatch.setattr(uia, '_recheck', lambda value: value)
    proof = host._discovery(window, lambda: None)
    assert proof['registered'] == []
    assert proof['effects'] == 'none'
    assert proof['not_applicable'] == {'reason': reason}
    assert proof['adapter']['provider'] == 'office-information-native'


@pytest.mark.parametrize('reason', ['office_information_cancelled',
    'windows_document_identity_mismatch', 'office_information_document_changed',
    'office_information_probe_unknown'])
def test_integrity_or_unknown_discovery_failure_never_hidden(monkeypatch, reason):
    from agent_service import office_information_host as host
    def failure(*args):
        raise ComputerError(reason)
    monkeypatch.setattr(native, 'probe', failure)
    with pytest.raises(ComputerError, match=reason):
        host._discovery({}, lambda: None)


def test_optional_discovery_cannot_hide_simultaneous_window_identity_drift(monkeypatch):
    from agent_service import office_information_host as host, computer_uia as uia
    def unsupported(*args):
        raise ComputerError('office_information_document_unsaved')
    def drift(*args):
        raise ComputerError('window_identity_changed')
    monkeypatch.setattr(native, 'probe', unsupported)
    monkeypatch.setattr(uia, '_recheck', drift)
    with pytest.raises(ComputerError, match='window_identity_changed'):
        host._discovery({}, lambda: None)


@pytest.mark.parametrize('changed_during_preparation', [False, True])
def test_reviewed_collapsed_scope_must_match_before_wordcount_dispatch(monkeypatch, tmp_path, changed_during_preparation):
    from agent_service import computer_uia as uia, windows_file_dialog as files, windows_access as access
    window = {'class_name': 'OpusApp', 'hwnd': 7}
    file_facts = {'path': 'source.docx', 'sha256': 'same', 'size': 1, 'mtime_ns': 2}
    flags = {'active': True, 'saved': True, 'read_only': False}
    expected_document = dict(file_facts, **flags)
    reviewed = {'kind': 'whole_document', 'selection': {'start': 0, 'end': 0, 'collapsed': True},
                'basis': 'native_COM_Selection_Range_and_Document_FullName'}
    moved = deepcopy(reviewed)
    moved['selection'].update(start=9, end=9)
    scopes = iter([reviewed, moved] if changed_during_preparation else [moved])
    bars = Pointer([('GetEnabledMso', 1, 1, 1), ('ExecuteMso', 2, 1, 1)], value=True)
    app = SimpleNamespace(pointer=Pointer([('CommandBars', 57, 2, 0)], value=bars))
    document = SimpleNamespace(FullName='source.docx')
    monkeypatch.setattr(uia, '_recheck', lambda value: value)
    monkeypatch.setattr(access, '_input_epoch', lambda: 1)
    monkeypatch.setattr(native, 'owned_windows', lambda *args: [])
    monkeypatch.setattr(files, '_document_application', lambda *args: (document, app))
    monkeypatch.setattr(files, 'bound_document', lambda *args: (document, flags))
    monkeypatch.setattr(native, '_file_facts', lambda *args: file_facts)
    monkeypatch.setattr(native, '_selection_scope', lambda *args: next(scopes))
    request = {'operation': 'information', 'window': window, 'capability_id': 'word.statistics',
               'phase': 'open', 'desired': True, 'binding': {'scope': reviewed}, 'resource': None}
    with pytest.raises(ComputerError, match='scope_changed|scope_invalid'):
        native.open_panel(window, expected_document, 'statistics', tmp_path, request=request)
    assert not any(call[0] == 2 for call in bars.calls), 'ExecuteMso was dispatched'
    assert list(tmp_path.iterdir()) == [], 'Scope rejection must happen before intent or worker files'


def semantic_document(values=((1, 2), (3, 4)), *, rows=2, columns=2, sheet_count=1):
    class Node(Pointer):
        def __init__(self, fields):
            self.fields = fields
            super().__init__([(key, index, 2, 1 if key == 'Item' else 0)
                              for index, key in enumerate(fields)])
        def Invoke(self, member, lcid, kind, result, *args):
            assert kind == 2, 'Workbook preservation must never invoke methods or writes'
            value = self.fields[list(self.fields)[member]]
            return value(*args) if callable(value) else value
    hidden = Node({'Hidden': False})
    row_collection = Node({'Count': rows, 'Item': lambda index: hidden})
    column_collection = Node({'Count': columns, 'Item': lambda index: hidden})
    used = Node({'Row': 1, 'Column': 1, 'Rows': row_collection, 'Columns': column_collection,
                 'Value2': values, 'Formula': values})
    sheet = Node({'Name': 'Data', 'Index': 1, 'Visible': -1, 'UsedRange': used,
                  'Rows': row_collection, 'Columns': column_collection,
                  'AutoFilterMode': False, 'FilterMode': False})
    sheets = Node({'Count': sheet_count, 'Item': lambda index: sheet})
    return SimpleNamespace(pointer=Node({'Worksheets': sheets}))


def test_bounded_snapshot_reads_values_formulas_visibility_and_filter_flags():
    result = native._workbook_semantics(semantic_document(), lambda: None)
    sheet = result['sheets'][0]
    assert sheet['values'] == sheet['formulas'] == [[1, 2], [3, 4]]
    assert sheet['hidden_rows'] == [[1, False], [2, False]]
    assert sheet['hidden_columns'] == [[1, False], [2, False]]
    assert sheet['filter'] == {'auto_filter_mode': False, 'filter_mode': False, 'filters': []}


@pytest.mark.parametrize('kwargs', [
    {'sheet_count': 9}, {'rows': 33, 'columns': 33},
    {'values': ((float('nan'), 2), (3, 4))},
    {'values': (('a' * 4001, 2), (3, 4))},
    {'values': (('汉' * 4000, '汉' * 4000), ('汉' * 4000, '汉' * 4000))},
    {'values': ((1, 2),)},
])
def test_snapshot_rejects_unbounded_unserializable_or_incomplete_data(kwargs):
    with pytest.raises(ComputerError, match='workbook_scope_unsupported'):
        native._workbook_semantics(semantic_document(**kwargs), lambda: None)


def dirty_binding(monkeypatch, *, actual_hash='same', actual_read_only=False, expected_saved=True):
    from agent_service import computer_uia as uia, windows_file_dialog as files
    window = {'class_name': 'XLMAIN'}
    expected = {'path': 'source.xlsx', 'sha256': 'same', 'saved': expected_saved,
                'active': True, 'read_only': False}
    request = {'window': window, 'capability_id': 'excel.display_formulas', 'desired': True,
               'binding': {'window': window, 'document': expected, 'semantic_snapshot_sha': 'snapshot'}}
    monkeypatch.setattr(uia, '_recheck', lambda value: value)
    monkeypatch.setattr(files, 'bound_document', lambda *args: (object(),
        {'active': True, 'saved': False, 'read_only': actual_read_only}))
    monkeypatch.setattr(native, '_file_facts', lambda path: {'path': path, 'sha256': actual_hash})
    effect = {'property': 'DisplayFormulas', 'before': {'value': False, 'saved': True},
              'after': {'value': True, 'saved': False}, 'semantic_snapshot_sha': 'snapshot',
              'input_epoch': 1, 'document_unchanged': True, 'semantics_unchanged': True}
    return request, effect


def test_only_proven_view_effect_lease_allows_saved_true_to_false(monkeypatch):
    request, effect = dirty_binding(monkeypatch)
    native._verify_binding(request, lambda: None, view_effect=effect)
    with pytest.raises(ComputerError, match='document_changed'):
        native._verify_binding(request, lambda: None)


@pytest.mark.parametrize('kwargs', [{'actual_hash': 'changed'}, {'actual_read_only': True},
                                   {'expected_saved': False}])
def test_view_effect_never_excuses_changed_bytes_flags_or_initially_dirty_document(monkeypatch, kwargs):
    request, effect = dirty_binding(monkeypatch, **kwargs)
    with pytest.raises(ComputerError, match='document_changed|document_unsaved'):
        native._verify_binding(request, lambda: None, view_effect=effect)


def test_semantics_changed_before_set_refuses_before_intent_or_put(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path)
    monkeypatch.setattr(native, '_workbook_semantics', lambda *args: {'schema': 1, 'sheets': [{'changed': True}]})
    with pytest.raises(ComputerError, match='workbook_semantics_changed'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 0
    assert not (tmp_path / 'native-intent.json').exists()


def test_semantics_changed_after_set_is_not_claimed_verified(monkeypatch, tmp_path):
    request, state = view_phase(monkeypatch, tmp_path)
    values = iter([request['binding']['workbook_semantics'], {'schema': 1, 'sheets': [{'changed': True}]}])
    monkeypatch.setattr(native, '_workbook_semantics', lambda *args: next(values))
    with pytest.raises(ComputerError, match='workbook_semantics_changed'):
        native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert state['writes'] == 1
    assert (tmp_path / 'native-intent.json').exists()
    assert not (tmp_path / 'native-outcome.json').exists()


def test_set_reports_actual_saved_false_without_altering_document_baseline(monkeypatch, tmp_path):
    from agent_service import windows_file_dialog as files
    request, state = view_phase(monkeypatch, tmp_path)
    monkeypatch.setattr(files, 'document_status', lambda *args:
                        {'active': True, 'read_only': False, 'saved': False})
    baseline = deepcopy(request['binding']['document'])
    result = native.information_phase(request, tmp_path, operation_root=tmp_path)
    assert result['actual_saved'] is False
    assert result['view_effect']['after'] == {'value': True, 'saved': False}
    assert result['view_effect']['before'] == {'value': False, 'saved': True}
    assert result['document'] == request['binding']['document'] == baseline
    assert state['writes'] == 1
