"""Exact-window Office information discovery and registered panel commands.

Existing ROT objects and type information are reused; unsupported metadata fails
closed. Only open_panel can execute the one registered information command.
Opening a panel is not completion of the information task.
"""
from hashlib import sha256
from pathlib import Path
import os
import threading
import time

from .computer import ComputerError, digest

REGISTERED = {
    'application': ('Dialogs', 'CommandBars', 'ActiveWindow', 'Selection'),
    'document': ('ComputeStatistics', 'FullName', 'Saved', 'ReadOnly'),
    'window': ('DisplayFormulas', 'Hwnd', 'ActiveSheet'),
    'sheet': ('Name', 'CodeName', 'Index'),
    'selection': ('Range',),
    'range': ('Start', 'End', 'Document'),
    'dialogs': ('Item', 'Count'),
    'command_bars': ('ExecuteMso', 'GetEnabledMso', 'GetPressedMso'),
}

# These are reviewed semantic resources, never caller-supplied COM names.
FEATURES = {
    'statistics': {'kind': 'panel', 'class_name': 'OpusApp',
                   'command_id': 'WordCount', 'dialog_id': 228,
                   'titles': ('字数统计', 'Word Count')},
    'display_formulas': {'kind': 'boolean_view', 'class_name': 'XLMAIN',
                         'property': 'DisplayFormulas'},
}


def _require(condition, code='office_information_probe_invalid'):
    if not condition:
        raise ComputerError(code)


def _metadata(pointer, names, check):
    """Read bounded ITypeInfo descriptors; never invoke discovered members."""
    check()
    try:
        info = pointer.GetTypeInfo(0)
        attributes = info.GetTypeAttr()
        count = attributes[6]
        _require(type(count) is int and 0 <= count <= 4096,
                 'office_information_typeinfo_scope')
        records = {name: [] for name in names}
        for index in range(count):
            check()
            desc = info.GetFuncDesc(index)
            declared = info.GetNames(desc[0])
            if not declared or declared[0] not in records:
                continue
            records[declared[0]].append({
                'dispid': desc[0], 'invkind': desc[4],
                'parameters': len(desc[2]), 'optional': max(desc[6], sum(
                    1 for argument in desc[2] if isinstance(argument, tuple)
                    and len(argument) > 1 and argument[1] & 16)),
            })
        return {'typeinfo': True, 'members': records,
                'type_guid': str(attributes[0]), 'function_count': count}
    except ComputerError:
        raise
    except Exception:
        # GetIDsOfNames resolves names only; it performs no PROPERTYGET/METHOD.
        records = {}
        for name in names:
            check()
            try:
                member = pointer.GetIDsOfNames(0, name)
                records[name] = {'dispid': member, 'signature_verified': False}
            except Exception:
                records[name] = None
        return {'typeinfo': False, 'members': records}


def _property(pointer, metadata, name, check):
    records = metadata['members'].get(name)
    _require(metadata['typeinfo'] is True and type(records) is list,
             'office_information_signature_unavailable')
    getters = [record for record in records
               if record['invkind'] == 2 and record['parameters'] == 0]
    _require(len(getters) == 1, 'office_information_getter_unavailable')
    check()
    return pointer.Invoke(getters[0]['dispid'], 0, 2, 1)


def _indexed_property(pointer, metadata, name, index, check):
    records = metadata.get('members', {}).get(name)
    _require(metadata.get('typeinfo') is True and type(records) is list,
             'office_information_workbook_scope_unsupported')
    getters = [row for row in records if row['invkind'] == 2
               and row['parameters'] - row['optional'] <= 1 <= row['parameters']]
    _require(len(getters) == 1, 'office_information_workbook_scope_unsupported')
    check()
    return pointer.Invoke(getters[0]['dispid'], 0, 2, 1, index)


def _workbook_semantics(document, check):
    """Bounded read-only workbook content/visibility/filter preservation proof.

    No full-workbook arbitrary dirty exception exists: a fresh saved workbook
    must have this same proof before and after the one registered view setter.
    """
    import math

    def meta(pointer, names):
        return _metadata(pointer, names, check)

    def get(pointer, metadata, name):
        return _property(pointer, metadata, name, check)

    def scalar(value):
        _require(value is None or type(value) in (str, int, float, bool),
                 'office_information_workbook_scope_unsupported')
        _require(not isinstance(value, str) or len(value) <= 4000,
                 'office_information_workbook_scope_unsupported')
        _require(not isinstance(value, float) or math.isfinite(value),
                 'office_information_workbook_scope_unsupported')
        return value

    def matrix(value, rows, columns):
        if rows == columns == 1 and not isinstance(value, (tuple, list)):
            return [[scalar(value)]]
        _require(isinstance(value, (tuple, list)) and len(value) == rows
                 and all(isinstance(row, (tuple, list)) and len(row) == columns for row in value),
                 'office_information_workbook_scope_unsupported')
        return [[scalar(cell) for cell in row] for row in value]

    def dimensions(pointer):
        metadata = meta(pointer, ('Row', 'Column', 'Rows', 'Columns'))
        row, column = get(pointer, metadata, 'Row'), get(pointer, metadata, 'Column')
        rows, columns = get(pointer, metadata, 'Rows'), get(pointer, metadata, 'Columns')
        row_count = get(rows, meta(rows, ('Count',)), 'Count')
        column_count = get(columns, meta(columns, ('Count',)), 'Count')
        _require(all(type(value) is int and value > 0 for value in (row, column, row_count, column_count))
                 and row + row_count <= 4097 and column + column_count <= 257,
                 'office_information_workbook_scope_unsupported')
        return {'row': row, 'column': column, 'rows': row_count, 'columns': column_count}

    root_meta = meta(document.pointer, ('Worksheets',))
    sheets = get(document.pointer, root_meta, 'Worksheets')
    collection_meta = meta(sheets, ('Count', 'Item'))
    count = get(sheets, collection_meta, 'Count')
    _require(type(count) is int and 1 <= count <= 8,
             'office_information_workbook_scope_unsupported')
    result, total_cells = [], 0
    for index in range(1, count + 1):
        check()
        sheet = _indexed_property(sheets, collection_meta, 'Item', index, check)
        sheet_meta = meta(sheet, ('Name', 'Index', 'Visible', 'UsedRange', 'Rows', 'Columns',
                                 'AutoFilterMode', 'FilterMode', 'AutoFilter'))
        used = get(sheet, sheet_meta, 'UsedRange')
        bounds = dimensions(used)
        total_cells += bounds['rows'] * bounds['columns']
        _require(total_cells <= 1024, 'office_information_workbook_scope_unsupported')
        used_meta = meta(used, ('Value2', 'Formula'))
        entry = {'name': get(sheet, sheet_meta, 'Name'), 'index': get(sheet, sheet_meta, 'Index'),
                 'visible': get(sheet, sheet_meta, 'Visible'), 'range': bounds,
                 'values': matrix(get(used, used_meta, 'Value2'), bounds['rows'], bounds['columns']),
                 'formulas': matrix(get(used, used_meta, 'Formula'), bounds['rows'], bounds['columns'])}
        _require(type(entry['name']) is str and 0 < len(entry['name']) <= 31
                 and type(entry['index']) is int and entry['index'] == index
                 and type(entry['visible']) is int and entry['visible'] in (-1, 0, 2),
                 'office_information_workbook_scope_unsupported')
        for collection, start, length, key in (
                ('Rows', bounds['row'], bounds['rows'], 'hidden_rows'),
                ('Columns', bounds['column'], bounds['columns'], 'hidden_columns')):
            parent = get(sheet, sheet_meta, collection)
            parent_meta = meta(parent, ('Item',))
            flags = []
            for position in range(start, start + length):
                item = _indexed_property(parent, parent_meta, 'Item', position, check)
                hidden = get(item, meta(item, ('Hidden',)), 'Hidden')
                _require(type(hidden) is bool, 'office_information_workbook_scope_unsupported')
                flags.append([position, hidden])
            entry[key] = flags
        mode, filtered = get(sheet, sheet_meta, 'AutoFilterMode'), get(sheet, sheet_meta, 'FilterMode')
        _require(type(mode) is bool and type(filtered) is bool,
                 'office_information_workbook_scope_unsupported')
        filter_proof = {'auto_filter_mode': mode, 'filter_mode': filtered, 'filters': []}
        if mode:
            auto_filter = get(sheet, sheet_meta, 'AutoFilter')
            filter_meta = meta(auto_filter, ('Range', 'Filters'))
            filter_proof['range'] = dimensions(get(auto_filter, filter_meta, 'Range'))
            filters = get(auto_filter, filter_meta, 'Filters')
            filters_meta = meta(filters, ('Count', 'Item'))
            filter_count = get(filters, filters_meta, 'Count')
            _require(type(filter_count) is int and 1 <= filter_count <= 256,
                     'office_information_workbook_scope_unsupported')
            for field in range(1, filter_count + 1):
                current = _indexed_property(filters, filters_meta, 'Item', field, check)
                current_meta = meta(current, ('On', 'Operator', 'Criteria1', 'Criteria2'))
                on = get(current, current_meta, 'On')
                _require(type(on) is bool, 'office_information_workbook_scope_unsupported')
                item = {'field': field, 'on': on}
                if on:
                    operator = get(current, current_meta, 'Operator')
                    _require(type(operator) is int and operator in (0, 1, 2),
                             'office_information_workbook_scope_unsupported')
                    item.update(operator=operator, criteria1=scalar(get(current, current_meta, 'Criteria1')))
                    if operator in (1, 2):
                        item['criteria2'] = scalar(get(current, current_meta, 'Criteria2'))
                filter_proof['filters'].append(item)
        entry['filter'] = filter_proof
        result.append(entry)
    snapshot = {'schema': 1, 'sheets': result}
    import json
    _require(len(json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode('utf-8')) <= 80_000,
             'office_information_workbook_scope_unsupported')
    return snapshot


def _signature(metadata, name, kind, parameters):
    records = metadata.get('members', {}).get(name, [])
    return (metadata.get('typeinfo') is True and type(records) is list
            and len([row for row in records if row['invkind'] == kind
                     and row['parameters'] == parameters]) == 1)


def _selection_scope(app, expected_path, check):
    """Attest the exact active document's insertion point without selecting."""
    from .windows_file_dialog import _local_path

    def read():
        app_meta = _metadata(app.pointer, REGISTERED['application'], check)
        selection = _property(app.pointer, app_meta, 'Selection', check)
        selection_meta = _metadata(selection, REGISTERED['selection'], check)
        selected_range = _property(selection, selection_meta, 'Range', check)
        range_meta = _metadata(selected_range, REGISTERED['range'], check)
        start = _property(selected_range, range_meta, 'Start', check)
        end = _property(selected_range, range_meta, 'End', check)
        document = _property(selected_range, range_meta, 'Document', check)
        document_meta = _metadata(document, REGISTERED['document'], check)
        full_name = _property(document, document_meta, 'FullName', check)
        _require(_local_path(full_name) == _local_path(expected_path)
                 and type(start) is int and type(end) is int and 0 <= start <= end,
                 'office_information_scope_invalid')
        _require(start == end, 'office_information_selection_not_collapsed')
        return {'kind': 'whole_document', 'selection': {
                    'start': start, 'end': end, 'collapsed': True},
                'basis': 'native_COM_Selection_Range_and_Document_FullName'}

    first, second = read(), read()
    _require(first == second, 'office_information_scope_changed')
    return first


def _view_binding(pointer, metadata, check, *, bound_hwnd=None):
    hwnd = _property(pointer, metadata, 'Hwnd', check)
    hwnd_source = 'ActiveWindow.Hwnd'
    if type(hwnd) is int and hwnd == 0 and bound_hwnd is not None:
        # WPS exposes the getter but returns zero for ActiveWindow.Hwnd; the
        # existing workbook attestation independently proves Windows(1).Hwnd.
        hwnd, hwnd_source = bound_hwnd, 'bound_document.Windows(1).Hwnd'
    _require(type(hwnd) is int and hwnd > 0, 'office_information_view_binding_invalid')
    sheet = _property(pointer, metadata, 'ActiveSheet', check)
    sheet_metadata = _metadata(sheet, REGISTERED['sheet'], check)

    def read():
        name = _property(sheet, sheet_metadata, 'Name', check)
        code_name = _property(sheet, sheet_metadata, 'CodeName', check)
        index = _property(sheet, sheet_metadata, 'Index', check)
        _require(type(name) is str and 0 < len(name) <= 31
                 and type(code_name) is str and len(code_name) <= 128
                 and type(index) is int and 1 <= index <= 1024,
                 'office_information_view_binding_invalid')
        return {'hwnd': hwnd, 'hwnd_source': hwnd_source,
                'sheet_name': name, 'sheet_code_name': code_name,
                'sheet_index': index}

    first, second = read(), read()
    _require(first == second, 'office_information_view_changed')
    return first


def _method(pointer, metadata, name, args, check):
    records = metadata['members'].get(name)
    _require(metadata.get('typeinfo') is True and type(records) is list,
             'office_information_signature_unavailable')
    methods = [record for record in records if record['invkind'] == 1
               and record['parameters'] - record['optional'] <= len(args)
               <= record['parameters']]
    _require(len(methods) == 1, 'office_information_method_unavailable')
    check()
    return pointer.Invoke(methods[0]['dispid'], 0, 1, 1, *args)


def owned_windows(window):
    """Only OS owner-chain and native identity metadata; no UI input."""
    import win32gui
    from .computer_uia import _identity
    from .windows_access import _owned, _process_owned
    result = []

    def visit(hwnd, unused):
        if not win32gui.IsWindowVisible(hwnd) or not _owned(hwnd, window['hwnd']):
            return
        class_name = win32gui.GetClassName(hwnd)
        if class_name.casefold() == 'tooltips_class32':
            return
        if (class_name == 'KLiteMainWindowShadowBorder'
                and not win32gui.GetWindowText(hwnd)):
            return
        identity = _identity(hwnd)
        _require(_process_owned(identity, window), 'office_information_owner_invalid')
        result.append(identity)
        _require(len(result) <= 16, 'office_information_owned_scope')

    win32gui.EnumWindows(visit, None)
    return result


def _atomic_write_new(path, value):
    from .office_host import _write_new
    path = Path(path)
    pending = path.with_name(path.name + '.pending')
    _require(not path.exists(), 'office_information_record_exists')
    _write_new(pending, value)
    _require(not path.exists(), 'office_information_record_exists')
    pending.rename(path)


def open_panel(window, expected_document, feature, directory, check=lambda: None, *, request=None,
               intent_directory=None):
    """One registered command, persistent intent, independently observed panel.

    The COM call can block. A monitoring thread writes an immutable open-result
    once a new exact-owner panel appears; the parent retains this worker until
    the panel is closed or the fixed worker deadline expires.
    """
    from .computer_uia import _recheck
    from . import windows_file_dialog as files
    from .office_host import _write_new
    from .windows_access import _input_epoch
    _require(feature == 'statistics', 'office_information_feature_unsupported')
    epoch = _input_epoch()
    fresh = _recheck(window)
    _require(fresh['class_name'] == FEATURES[feature]['class_name'],
             'office_information_feature_unsupported')
    _require(not owned_windows(fresh), 'office_information_existing_dialog')
    document, app = files._document_application(fresh, check)
    before = _file_facts(document.FullName)
    bound, status = files.bound_document(fresh, before['path'], check)
    document_facts = dict(before, **status)
    _require(document_facts == expected_document and status['active'] is True
             and status['saved'] is True, 'office_information_document_changed')
    scope = _selection_scope(app, before['path'], check)
    if request is not None:
        _require(request['binding'].get('scope') == scope,
                 'office_information_scope_invalid')
    app_metadata = _metadata(app.pointer, REGISTERED['application'], check)
    bars = _property(app.pointer, app_metadata, 'CommandBars', check)
    metadata = _metadata(bars, REGISTERED['command_bars'], check)
    enabled = _method(bars, metadata, 'GetEnabledMso', ('WordCount',), check)
    _require(enabled is True, 'office_information_command_disabled')
    _require(not owned_windows(fresh), 'office_information_existing_dialog')
    _, current_status = files.bound_document(fresh, before['path'], check)
    _require(current_status == status and _file_facts(before['path']) == before,
             'office_information_document_changed')
    _recheck(fresh)
    _require(_selection_scope(app, before['path'], check) == scope,
             'office_information_scope_changed')
    _require(_input_epoch() == epoch, 'office_information_user_interrupted')
    directory = Path(directory)
    intent = {
        'operation': 'open', 'feature': feature, 'window': fresh,
        'document': document_facts, 'command_id': 'WordCount',
        'scope': scope,
        'dispatch_limit': 1, 'worker_pid': os.getpid(),
        'input_epoch': epoch,
        'request_sha': digest(request or {'operation': 'open', 'window': window,
                               'feature': feature, 'document': expected_document})}
    _atomic_write_new(directory / 'native-intent.json', intent)
    if intent_directory is not None:
        _atomic_write_new(Path(intent_directory) / 'native-intent.json', intent)
    finished = threading.Event()

    def monitor():
        try:
            while not finished.wait(.08):
                check()
                _recheck(fresh)
                _require(_input_epoch() == epoch, 'office_information_user_interrupted')
                dialogs = owned_windows(fresh)
                if not dialogs:
                    continue
                _require(len(dialogs) == 1 and dialogs[0]['title'] in
                         FEATURES[feature]['titles'], 'office_information_unexpected_dialog')
                _require(_file_facts(before['path']) == before,
                         'office_information_document_changed')
                _atomic_write_new(directory / 'native-open-result.json', {
                    'state': 'opened', 'effects': 'panel_opened', 'feature': feature,
                    'window': fresh, 'document': document_facts, 'panel': dialogs[0],
                    'worker_pid': os.getpid(), 'verification': 'os_owner_and_title'})
                # The immutable intent carries the fresh pre-open scope;
                # modal WPS may refuse subsequent cross-client COM reads.
                return
        except Exception as exc:
            _atomic_write_new(directory / 'native-open-result.json', {
                'state': 'unknown', 'effects': 'unknown', 'feature': feature,
                'code': str(exc) if isinstance(exc, ComputerError)
                        else 'office_information_monitor_unknown',
                'worker_pid': os.getpid()})

    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    try:
        returned = _method(bars, metadata, 'ExecuteMso', ('WordCount',), check)
        # Modeless commands may return before their window is visible.
        until = time.monotonic() + 8
        while not (directory / 'native-open-result.json').exists() and time.monotonic() < until:
            check()
            time.sleep(.08)
        _require((directory / 'native-open-result.json').exists(),
                 'office_information_open_unverified')
        return {'state': 'command_returned', 'effects': 'dispatched',
                'feature': feature, 'returned_none': returned is None}
    finally:
        finished.set()


def _file_facts(path):
    from .windows_file_dialog import _local_path
    path = _local_path(path)
    first = path.stat()
    _require(0 < first.st_size <= 20_000_000,
             'office_information_file_size')
    digest = sha256(path.read_bytes()).hexdigest()
    second = path.stat()
    _require((first.st_size, first.st_mtime_ns, first.st_ino) ==
             (second.st_size, second.st_mtime_ns, second.st_ino),
             'office_information_file_changed')
    return {'path': str(path), 'sha256': digest, 'size': second.st_size,
            'mtime_ns': second.st_mtime_ns}


def probe(window, check=lambda: None):
    """Return safe metadata and the current registered boolean view property.

    Exact active document, Saved/ReadOnly, HWND/process and disk bytes are
    attested before and after. Property changes and Office methods are absent.
    """
    from . import computer_uia as uia
    from . import windows_file_dialog as files
    from . import windows_workbook_binding as books
    check()
    fresh = uia._recheck(window)
    _require(fresh['class_name'] in {'OpusApp', 'XLMAIN'},
             'office_information_application_unsupported')
    if fresh['class_name'] == 'OpusApp':
        document, app = files._document_application(fresh, check)
    else:
        document, app, _ = books._workbook_application(fresh, check)
    before = _file_facts(document.FullName)
    bound, status = files.bound_document(fresh, before['path'], check)
    _require(status['active'] is True and status['saved'] is True,
             'office_information_document_unsaved')
    result = {'schema': 1, 'operation': 'discover', 'effects': 'none',
              'window': fresh, 'document': dict(before, **status),
              'capabilities': {}, 'values': {}, 'registered': []}
    for label, obj in (('application', app), ('document', bound)):
        result['capabilities'][label] = _metadata(obj.pointer, REGISTERED[label], check)
    if fresh['class_name'] == 'OpusApp':
        result['scope'] = _selection_scope(app, before['path'], check)
    app_meta = result['capabilities']['application']
    for name, label in (('ActiveWindow', 'window'), ('Dialogs', 'dialogs'),
                        ('CommandBars', 'command_bars')):
        try:
            pointer = _property(app.pointer, app_meta, name, check)
        except ComputerError as exc:
            result['capabilities'][label] = {'available': False, 'reason': str(exc)}
            continue
        _require(hasattr(pointer, 'GetTypeInfo'), 'office_information_object_invalid')
        metadata = _metadata(pointer, REGISTERED[label], check)
        result['capabilities'][label] = metadata
        if label == 'window' and fresh['class_name'] == 'XLMAIN':
            try:
                handles = books._handles(bound, app, fresh)
                view = _view_binding(pointer, metadata, check, bound_hwnd=handles[0])
                value = _property(pointer, metadata, 'DisplayFormulas', check)
                _require(type(value) is bool, 'office_information_boolean_invalid')
                result['values']['display_formulas'] = value
                result['view_binding'] = view
                semantics = _workbook_semantics(bound, check)
                result['workbook_semantics'] = semantics
                result['semantic_snapshot_sha'] = digest(semantics)
                if _signature(metadata, 'DisplayFormulas', 4, 1):
                    result['registered'].append('excel.display_formulas')
            except ComputerError as exc:
                if str(exc) == 'office_information_workbook_scope_unsupported':
                    raise
                result['values']['display_formulas_unavailable'] = str(exc)
    command_metadata = result['capabilities'].get('command_bars', {})
    if (fresh['class_name'] == 'OpusApp'
            and _signature(command_metadata, 'ExecuteMso', 1, 1)
            and _signature(command_metadata, 'GetEnabledMso', 1, 1)):
        result['registered'].append('word.statistics')
    check()
    _, final_status = files.bound_document(fresh, before['path'], check)
    _require(final_status == status and _file_facts(before['path']) == before,
             'office_information_document_changed')
    uia._recheck(fresh)
    if fresh['class_name'] == 'OpusApp':
        _require(_selection_scope(app, before['path'], check) == result['scope'],
                 'office_information_scope_changed')
    elif 'workbook_semantics' in result:
        _require(_workbook_semantics(bound, check) == result['workbook_semantics'],
                 'office_information_workbook_semantics_changed')
    check()
    return result


def _verify_binding(request, check, *, view_effect=None):
    from .computer_uia import _recheck
    from .windows_file_dialog import bound_document
    proof = request['binding']
    _require(type(proof) is dict and proof.get('window') == request['window']
             and type(proof.get('document')) is dict,
             'office_information_binding_invalid')
    fresh = _recheck(request['window'])
    expected = proof['document']
    _require(expected.get('saved') is True, 'office_information_document_unsaved')
    try:
        document, status = bound_document(fresh, expected['path'], check)
    except ComputerError as exc:
        # WPS refuses cross-client COM reads while its modal information panel
        # is open. Preserve the original pre-open FullName/active/Saved proof;
        # do not pretend these flags were read again. This lease authorizes
        # only reading/closing that exact panel, never document/view changes.
        panel = request.get('modal_lease')
        if panel is None and request.get('capability_id') == 'word.statistics' and request.get('resource'):
            panel = _resource(request).get('resource')
        _require(str(exc) == 'windows_document_com_unreadable'
                 and fresh['class_name'] == 'OpusApp' and type(panel) is dict,
                 'office_information_document_unreadable')
        import win32gui
        from .computer import same_identity
        panels = owned_windows(fresh)
        _require(not win32gui.IsWindowEnabled(fresh['hwnd'])
                 and len(panels) == 1 and same_identity(panels[0], panel)
                 and panels[0]['title'] == panel['title']
                 and panel['title'] in FEATURES['statistics']['titles']
                 and fresh['title'] == request['window']['title']
                 and dict(_file_facts(expected['path']), active=True,
                          saved=True, read_only=expected['read_only']) == expected,
                 'office_information_modal_lease_invalid')
        return fresh, None
    facts = dict(_file_facts(expected['path']), **status)
    preserved = facts == expected
    if not preserved and view_effect is not None:
        _require(request.get('capability_id') == 'excel.display_formulas'
                 and view_effect.get('property') == 'DisplayFormulas'
                 and view_effect.get('before', {}).get('saved') is True
                 and view_effect.get('after', {}).get('saved') is False
                 and view_effect.get('after', {}).get('value') is request.get('desired')
                 and view_effect.get('semantic_snapshot_sha') == request['binding'].get('semantic_snapshot_sha')
                 and view_effect.get('document_unchanged') is True
                 and view_effect.get('semantics_unchanged') is True,
                 'office_information_view_effect_invalid')
        preserved = (expected.get('saved') is True and facts.get('saved') is False
                     and dict(facts, saved=True) == expected)
    _require(preserved and status['active'] is True,
             'office_information_document_changed')
    return fresh, document


def _resource(request):
    """Validate a previous production receipt, not caller-supplied HWNDs."""
    from .computer import read_record, safe_root
    from .office_information import verify_information_resource
    trusted_prior = verify_information_resource(request)
    receipt = request.get('resource')
    _require(type(receipt) is dict and set(receipt) == {'root', 'sha256', 'result'},
             'office_information_resource_invalid')
    root = safe_root(receipt['root'])
    after = read_record(root / 'information-after.json')
    outcome = read_record(root / 'native-outcome.json')
    prior = receipt['result']
    _require(digest(after) == receipt['sha256']
             and after.get('observation', {}).get('information', {}).get('raw') == prior
             and outcome == {'ok': True, 'result': prior}
             and prior.get('document') == request['binding']['document']
             and prior.get('window') == request['window']
             and prior.get('capability_id') == request['capability_id']
             and prior.get('verified') is True,
             'office_information_resource_invalid')
    _require(prior == trusted_prior, 'office_information_resource_invalid')
    return prior


def _panel_identity(request, *, allow_absent=False):
    from .computer_uia import _recheck
    from .computer import same_identity
    prior = _resource(request)
    _require(prior.get('phase') in {'open', 'capture'} and type(prior.get('resource')) is dict,
             'office_information_resource_invalid')
    expected = prior['resource']
    windows = owned_windows(request['window'])
    if not windows and allow_absent:
        import win32gui
        _require(not win32gui.IsWindow(expected['hwnd']),
                 'office_information_panel_identity_changed')
        return None
    _require(len(windows) == 1 and same_identity(windows[0], expected)
             and windows[0]['title'] == expected['title']
             and expected['title'] in FEATURES['statistics']['titles'],
             'office_information_panel_identity_changed')
    _recheck(expected)
    return expected


def _panel_text(panel, check, *, with_scope=False):
    from .windows_access import _tree
    first, _ = _tree(panel, check, reject_password=True)
    second, _ = _tree(panel, check, reject_password=True)
    _require(not first['truncated'] and not second['truncated'],
             'office_information_panel_truncated')

    def texts(observation):
        result = []
        for control in observation['controls']:
            if control['type'] == 'Text' and control.get('visible'):
                text = control.get('name', '').strip()
                if text:
                    result.append(text)
        return result

    first_texts, second_texts = texts(first), texts(second)
    _require(first_texts == second_texts and 0 < len(first_texts) <= 80,
             'office_information_panel_unstable')
    if with_scope:
        first_scope, second_scope = _statistics_checkbox(first), _statistics_checkbox(second)
        _require(first_scope == second_scope, 'office_information_scope_changed')
        return {'visible_text': first_texts, 'statistics_scope': first_scope}
    return first_texts


def _statistics_checkbox(observation):
    import re
    names = {'包括文本框、脚注和尾注',
             'Include textboxes, footnotes and endnotes',
             'Include text boxes, footnotes and endnotes'}
    matches = []
    for control in observation['controls']:
        name = control.get('name', '')
        label = re.sub(r'\s*[（(]&?[A-Za-z][）)]\s*$', '', name).replace('&', '').strip()
        if control.get('type') == 'CheckBox' and control.get('visible') and label in names:
            matches.append(control)
    _require(len(matches) == 1, 'office_information_statistics_scope_unreadable')
    checkbox = matches[0]
    checked = checkbox.get('checked')
    _require(type(checked) in (int, bool) and checked in (0, 1),
             'office_information_statistics_scope_unreadable')
    return {'selection_scope': 'whole_document',
            'include_textboxes_footnotes_endnotes': bool(checked),
            'checkbox': {key: checkbox.get(key) for key in ('id', 'runtime_id', 'name', 'checked')},
            'source': 'native_UIA_owned_panel_CheckBox_ToggleState_two_reads'}


def _statistics(texts):
    import re
    labels = {'页数': 'pages', '字数': 'words', '字符数（不计空格）': 'characters_no_spaces',
              '字符数(不计空格)': 'characters_no_spaces', '字符数（计空格）': 'characters_with_spaces',
              '字符数(计空格)': 'characters_with_spaces', '字符数': 'characters',
              '段落数': 'paragraphs', '段数': 'paragraphs', '行数': 'lines',
              'Pages': 'pages', 'Words': 'words', 'Paragraphs': 'paragraphs',
              'Characters (no spaces)': 'characters_no_spaces',
              'Characters (with spaces)': 'characters_with_spaces'}
    values = {}
    for index, text in enumerate(texts):
        label = text.rstrip(':：').strip()
        number = None
        if label in labels and index + 1 < len(texts):
            number = texts[index + 1].replace(',', '').strip()
        else:
            match = re.fullmatch(r'(.+?)[：:]\s*([0-9,]+)', text)
            if match:
                label, number = match[1].strip(), match[2].replace(',', '')
        if label not in labels or number is None or not number.isdecimal():
            continue
        key = labels[label]
        _require(key not in values, 'office_information_statistics_ambiguous')
        values[key] = int(number)
    _require('words' in values and len(values) >= 2,
             'office_information_statistics_unreadable')
    return {'statistics': values, 'visible_text': texts}


def information_phase(request, directory, check=lambda: None, *, operation_root=None):
    """Execute one registered semantic phase in the native supervised worker."""
    from .office_host import _write_new
    from .windows_access import _input_epoch
    from .computer_uia import _recheck
    _require(type(request) is dict and request.get('operation') == 'information',
             'office_information_request_invalid')
    phase, capability = request.get('phase'), request.get('capability_id')
    allowed = {'word.statistics': {'open', 'capture', 'close', 'inspect'},
               'excel.display_formulas': {'set', 'readback', 'inspect'}}
    _require(capability in allowed and phase in allowed[capability]
             and type(request.get('desired')) is bool,
             'office_information_request_invalid')
    _require(capability != 'word.statistics' or request['desired'] is True,
             'office_information_request_invalid')
    if phase == 'inspect':
        _require(request.get('desired_phase') in allowed[capability] - {'inspect'},
                 'office_information_request_invalid')
    else:
        from .office_information import verify_information_dispatch
        _require(operation_root is not None, 'office_information_dispatch_untrusted')
        verify_information_dispatch(request, operation_root)
    epoch = _input_epoch()
    view_effect = None
    if (capability == 'excel.display_formulas'
            and (phase == 'readback' or phase == 'inspect' and request.get('desired_phase') == 'readback')):
        view_effect = _resource(request).get('view_effect')
        _require(type(view_effect) is dict, 'office_information_view_effect_invalid')
    fresh, document = _verify_binding(request, check, view_effect=view_effect)
    _require(capability in request['binding'].get('registered', []),
             'office_information_feature_unsupported')
    raw = {'window': request['window'], 'document': request['binding']['document'],
           'capability_id': capability, 'phase': phase, 'verified': True,
           'resource': None, 'value': None, 'source': '', 'dispatch_count': 0}
    raw['adapter'] = request['adapter']
    raw['binding_evidence'] = ('fresh_COM_active_saved_and_disk' if document is not None
        else 'original_preopen_COM_and_current_exact_modal_owner_disabled_parent_and_disk')
    directory = Path(directory)

    def stable():
        check()
        _verify_binding(request, check, view_effect=view_effect)
        _require(_input_epoch() == epoch, 'office_information_user_interrupted')

    def intent():
        stable()
        _write_new(directory / 'native-intent.json', {'request_sha': digest(request),
            'phase': phase, 'input_epoch': epoch, 'dispatch_limit': 1,
            'document': request['binding']['document']})

    if capability == 'word.statistics':
        _require(fresh['class_name'] == 'OpusApp', 'office_information_feature_unsupported')
        if phase == 'open':
            _require(request.get('resource') is None, 'office_information_resource_invalid')
            publication = directory / 'native-publication.json'
            intent_directory = None
            if publication.exists():
                from .computer import read_record, safe_root
                published = read_record(publication)
                intent_directory = safe_root(operation_root)
                _require(published.get('request_sha') == digest(request)
                         and safe_root(published['directory']) == intent_directory
                         and read_record(intent_directory / 'native-request.json') == request,
                         'office_information_publication_invalid')
            return open_panel(fresh, request['binding']['document'], 'statistics', directory,
                              check, request=request, intent_directory=intent_directory)
        desired_phase = request.get('desired_phase') if phase == 'inspect' else phase
        if desired_phase == 'open' and phase == 'inspect':
            _require(not owned_windows(fresh), 'office_information_existing_dialog')
            raw.update(satisfied=False, resource={'window': fresh}, source='bound_document_and_no_owned_panel')
        else:
            panel = _panel_identity(request, allow_absent=phase == 'inspect' and desired_phase == 'close')
            previous = _resource(request)
            scope = previous.get('scope')
            _require(type(scope) is dict and scope.get('kind') == 'whole_document'
                     and scope.get('selection', {}).get('collapsed') is True,
                     'office_information_scope_invalid')
            raw['scope'] = scope
            if phase == 'inspect':
                raw.update(satisfied=desired_phase == 'close' and panel is None,
                           resource=_resource(request)['resource'], source='native_exact_owner_panel_liveness')
            elif phase == 'capture':
                _require(_resource(request)['phase'] == 'open', 'office_information_phase_order')
                intent()
                captured = _panel_text(panel, check, with_scope=True)
                _panel_identity(request)
                value = _statistics(captured['visible_text'])
                value['statistics_scope'] = captured['statistics_scope']
                raw.update(resource=panel, value=value, source='native_UIA_exact_owned_panel_static_text_and_scope_two_reads')
            else:
                _require(_resource(request)['phase'] == 'capture', 'office_information_phase_order')
                from pywinauto import Desktop
                root = Desktop(backend='uia').window(handle=panel['hwnd']).wrapper_object()
                closer = root.iface_window
                _panel_identity(request)
                intent()
                closer.Close()
                raw['dispatch_count'] = 1
                until = time.monotonic() + 5
                while time.monotonic() < until:
                    check()
                    import win32gui
                    if not win32gui.IsWindow(panel['hwnd']):
                        break
                    time.sleep(.05)
                _require(not win32gui.IsWindow(panel['hwnd']) and not owned_windows(fresh),
                         'office_information_close_unverified')
                raw.update(resource=panel, value={'closed': True}, source='native_UIA_WindowPattern_Close_and_exact_HWND_destroyed')
    else:
        _require(fresh['class_name'] == 'XLMAIN' and not owned_windows(fresh),
                 'office_information_existing_dialog')
        app = document.Application
        app_meta = _metadata(app.pointer, REGISTERED['application'], check)
        view = _property(app.pointer, app_meta, 'ActiveWindow', check)
        metadata = _metadata(view, REGISTERED['window'], check)
        from .windows_workbook_binding import _handles
        handles = _handles(document, app, fresh)
        binding = _view_binding(view, metadata, check, bound_hwnd=handles[0])
        _require(binding == request['binding'].get('view_binding'), 'office_information_view_changed')
        value = _property(view, metadata, 'DisplayFormulas', check)
        _require(type(value) is bool, 'office_information_boolean_invalid')
        expected_semantics = request['binding'].get('workbook_semantics')
        _require(type(expected_semantics) is dict
                 and digest(expected_semantics) == request['binding'].get('semantic_snapshot_sha'),
                 'office_information_workbook_snapshot_invalid')
        _require(_workbook_semantics(document, check) == expected_semantics,
                 'office_information_workbook_semantics_changed')
        if phase == 'set':
            _require(request.get('resource') is None, 'office_information_resource_invalid')
            _require(_signature(metadata, 'DisplayFormulas', 4, 1), 'office_information_setter_unavailable')
            before_value = value
            _require(before_value is request['binding']['values']['display_formulas'],
                     'office_information_view_changed')
            intent()
            if value != request['desired']:
                _require(_view_binding(view, metadata, check, bound_hwnd=handles[0]) == binding,
                         'office_information_view_changed')
                setters = [row for row in metadata['members']['DisplayFormulas']
                           if row['invkind'] == 4 and row['parameters'] == 1]
                view.Invoke(setters[0]['dispid'], 0, 4, 0, request['desired'])
                raw['dispatch_count'] = 1
            value = _property(view, metadata, 'DisplayFormulas', check)
            from .windows_file_dialog import document_status
            actual_status = document_status(fresh, request['binding']['document']['path'], check)
            _require(type(actual_status.get('saved')) is bool, 'office_information_view_effect_invalid')
            view_effect = {'property': 'DisplayFormulas',
                'before': {'value': before_value, 'saved': True},
                'after': {'value': value, 'saved': actual_status['saved']},
                'semantic_snapshot_sha': request['binding']['semantic_snapshot_sha'],
                'input_epoch': epoch, 'document_unchanged': True, 'semantics_unchanged': True}
        elif phase == 'readback':
            prior = _resource(request)
            _require(prior.get('phase') == 'set' and prior['resource'] == binding,
                     'office_information_phase_order')
            intent()
        elif request.get('desired_phase') == 'readback':
            prior = _resource(request)
            _require(prior.get('phase') == 'set' and prior['resource'] == binding,
                     'office_information_phase_order')
        _require(_view_binding(view, metadata, check, bound_hwnd=handles[0]) == binding,
                 'office_information_view_changed')
        _require(_property(view, metadata, 'DisplayFormulas', check) is value,
                 'office_information_view_changed')
        _require(_workbook_semantics(document, check) == expected_semantics,
                 'office_information_workbook_semantics_changed')
        if view_effect is not None:
            from .windows_file_dialog import document_status
            actual_status = document_status(fresh, request['binding']['document']['path'], check)
            _require(actual_status.get('saved') is view_effect['after']['saved'],
                     'office_information_document_changed')
            raw.update(actual_saved=actual_status['saved'], view_effect=view_effect)
            raw['binding_evidence'] = 'fresh_COM_actual_saved_and_unchanged_workbook_semantics_and_disk'
        raw.update(resource=binding, value=value, source='native_COM_ActiveWindow_DisplayFormulas_and_exact_sheet_binding')
        if phase == 'inspect':
            raw['satisfied'] = value == request['desired']
        else:
            _require(value is request['desired'], 'office_information_view_unverified')
    stable()
    return raw


def _legacy_open(root, window, document=None):
    from .computer import read_record, safe_root
    root = safe_root(root)
    request = read_record(root / 'native-request.json')
    intent = read_record(root / 'native-intent.json')
    opened = read_record(root / 'parent-open-result.json')
    observed = read_record(root / 'native-open-result.json')
    worker = read_record(root / 'native-worker.json')
    _require(request.get('operation') == 'open' and request.get('feature') == 'statistics'
             and request.get('window') == window
             and (document is None or request.get('document') == document)
             and intent.get('request_sha') == digest(request)
             and intent.get('dispatch_limit') == 1 and intent.get('command_id') == 'WordCount'
             and opened == dict(observed, worker=worker)
             and opened.get('state') == 'opened' and opened.get('effects') == 'panel_opened'
             and opened.get('window') == window
             and opened.get('document') == request['document']
             and opened.get('worker_pid') == worker.get('pid'),
             'office_information_adoption_invalid')
    return root, opened



def diagnostic_phase(request, directory, check=lambda: None):
    """Finish the original explicit compatibility probe, never create a task."""
    from .computer import same_identity
    from .office_host import _write_new
    from .windows_access import _input_epoch
    from .computer_uia import _recheck
    _require(request.get('phase') in {'capture', 'close'}, 'office_information_request_invalid')
    epoch = _input_epoch()
    original, opened = _legacy_open(request['open_root'], request['window'])
    binding = {'window': request['window'], 'document': opened['document'],
               'registered': ['word.statistics']}
    checked = {'window': request['window'], 'binding': binding,
               'modal_lease': opened['panel']}
    fresh, _ = _verify_binding(checked, check)
    panels = owned_windows(fresh)
    panel = opened['panel']
    _require(len(panels) == 1 and same_identity(panels[0], panel)
             and panels[0]['title'] == panel['title'], 'office_information_panel_identity_changed')
    phase = request['phase']
    _require(_input_epoch() == epoch, 'office_information_user_interrupted')
    _write_new(Path(directory) / 'native-intent.json', {'request_sha': digest(request),
                'input_epoch': epoch, 'phase': phase, 'diagnostic_only': True,
                'original_open': str(original)})
    if phase == 'capture':
        value = _statistics(_panel_text(panel, check))
        source = 'diagnostic_native_UIA_original_owned_panel_static_text_two_reads'
    else:
        from pywinauto import Desktop
        import win32gui
        closer = Desktop(backend='uia').window(handle=panel['hwnd']).wrapper_object().iface_window
        _recheck(panel)
        _verify_binding(checked, check)
        _require(_input_epoch() == epoch, 'office_information_user_interrupted')
        closer.Close()
        until = time.monotonic() + 5
        while win32gui.IsWindow(panel['hwnd']) and time.monotonic() < until:
            check()
            time.sleep(.05)
        _require(not win32gui.IsWindow(panel['hwnd']) and not owned_windows(fresh),
                 'office_information_close_unverified')
        value, source = {'closed': True}, 'diagnostic_UIA_WindowPattern_Close_original_panel_destroyed'
    _verify_binding(checked, check)
    _require(_input_epoch() == epoch, 'office_information_user_interrupted')
    return {'window': request['window'], 'document': opened['document'],
            'capability_id': 'word.statistics', 'phase': phase, 'verified': True,
            'resource': panel, 'value': value, 'source': source, 'diagnostic_only': True,
            'original_open': str(original)}
