"""Reviewed release gate for the new semantic Office actions."""
from hashlib import sha256
from pathlib import Path
import re

from .computer import ROOT, digest, read_record, safe_root, write_new

STORE = ROOT / 'data' / 'office_action_qualification'
FILES = ('office_action_native.py', 'office_action_batch.py', 'office_action_planner.py',
         'office_action_host.py', 'office_action_release.py', 'office_action_panel.py', 'office_action_guard.py',
         'office_action_recheck.py', 'office_action_recheck_host.py',
         'office_edit.py', 'office_source.py')

REQUIRED_TESTS = frozenset({'test_office_action_batch.py', 'test_office_action_native.py',
    'test_office_action_planner.py', 'test_office_action_panel.py', 'test_office_action_release.py',
    'test_office_action_guard.py', 'test_office_action_preflight_recovery.py',
    'test_office_action_saved_recovery.py', 'test_office_action_recheck.py'})
ADDITIONAL_TESTS = frozenset({'test_office_edit_filtered.py', 'test_office_action_source.py',
    'test_office_edit_adapter.py', 'test_office_edit_adapter_panel.py', 'test_office_task_entry.py',
    'test_office_task_entry_gui.py', 'test_office_action_edit_handoff.py', 'test_office_stable_verified.py',
    'test_daily_task_routing.py'})


def _qualification_test_files(files):
    return (type(files) is list and all(type(name) is str for name in files)
            and len(files) == len(set(files)) and REQUIRED_TESTS <= set(files)
            and set(files) <= REQUIRED_TESTS | ADDITIONAL_TESTS)


def _reviewed_filter_edit_compatible(previous, current):
    """Authenticate the exact reviewed spreadsheet-only filter-name patch."""
    import ast
    from copy import deepcopy
    try:
        before, after = ast.parse(previous), ast.parse(current)
        helpers = [node for node in after.body if isinstance(node, ast.FunctionDef)
                   and node.name == '_filter_defined_names']
        if len(helpers) != 1 or sha256(ast.dump(helpers[0], include_attributes=False).encode()).hexdigest() != 'b5aa16d16a894684676b876cfa94858e7686a032ad5a212d72f94b805fe26ff1':
            return False
        if any(isinstance(node, ast.FunctionDef) and node.name == '_filter_defined_names' for node in before.body):
            return False
        observers = [node for node in before.body if isinstance(node, ast.FunctionDef) and node.name == '_observe']
        if len(observers) != 1:
            return False
        observer = observers[0]
        old_guard = ast.parse('''if any(type(cell["value"]) is dict for sheet in output for cell in sheet["cells"]):
    workbook = _xml(parts["xl/workbook.xml"])
    if workbook.findall(f"{{{S}}}definedNames/{{{S}}}definedName"):
        raise EditError("edit_formula_unsupported")
    _formula_expectations(observed)
''').body[0]
        matches = [index for index, node in enumerate(observer.body)
                   if ast.dump(node, include_attributes=False) == ast.dump(old_guard, include_attributes=False)]
        if len(matches) != 1:
            return False
        new_guard = deepcopy(old_guard)
        new_guard.body = [new_guard.body[-1]]
        index = matches[0]
        observer.body[index:index + 1] = [ast.parse('_filter_defined_names(parts, sheets)').body[0], new_guard]
        before.body.insert(before.body.index(observer), deepcopy(helpers[0]))
        return ast.dump(before, include_attributes=False) == ast.dump(after, include_attributes=False)
    except (SyntaxError, ValueError, TypeError):
        return False


def fingerprint():
    from .office_edit_adapter import implementation_sha256
    base = Path(__file__).parent
    return digest({'new': {name: sha256((base / name).read_bytes()).hexdigest() for name in FILES},
                   'existing_dependencies': implementation_sha256()})


def _reviewed_mixed_document_guard_compatible(previous, current):
    """Only exact reviewed mixed-WPS, MCP and observation patches inherit.

    The complete archived and current files are authenticated, including the
    unchanged native input epoch used by OfficeGuard. No other Windows driver
    edit, optional guard mutation or added function can inherit this evidence.
    The MCP extension preserves the same authenticated archived source; an
    intermediate reviewed driver never becomes an arbitrary inheritance base.
    """
    return (sha256(previous).hexdigest() == '4e4fd9b41e52f5627fb41fcf35c34b2d65ce756045df9e1edf1c9bc045f713df'
            and sha256(current).hexdigest() in {
                '3a48611226b799f12c1cc5a46844234310ca289955951975a0f016663f832d51',
                'a986aec4cef0d557ae090863691f7bc7aaaa62b1671f62f5c0b8a6f029ac531b',
                '6c4a79f94bbf1017ed95ef89bf847de902f94f9276079223e71a4a68c5179cef',
                'd53c3cab5df013f73d61c368965127dc0d14711286e19c8f491ef1e52a4d882a'})


def _reviewed_excel_compatible(compatibility, old_fingerprint, *, word=False):
    """Narrow inheritance: unchanged executor, stronger offline verification.

    Archived native operations retain their execution and document guards.
    Only reviewed disk-validator changes, the Excel archive's Word-only handle
    correction, and the exact spreadsheet filter-name reader patch may differ.
    Current artifact verification and a new explicit release remain mandatory.
    """
    import ast
    if type(compatibility) is not dict or set(compatibility) != {'source_map', 'execution_fingerprint'}:
        return False
    if compatibility['execution_fingerprint'] != old_fingerprint: return False
    mapping_path = safe_root(compatibility['source_map'])
    mapping = read_record(mapping_path)
    names = {'office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
             'office_edit.py', 'office_source.py', 'windows_access.py'}
    if set(mapping) != names or digest(mapping) != old_fingerprint: return False
    allowed = ({'_package_equal', 'validate_result'} if word else
               {'_dimensions', '_named_style_flags', '_xml_cells', 'inspect', '_xf_flags', '_package_equal', 'validate_result'})
    for name in names:
        previous = (mapping_path.parent / name).read_bytes()
        current = (Path(__file__).parent / name).read_bytes()
        if sha256(previous).hexdigest() != mapping[name]: return False
        if name == 'office_action_guard.py':
            if word:
                if previous != current: return False
                continue
            before = b'self.hwnd = int(app.Hwnd)'
            after = b'self.hwnd = int(document.ActiveWindow.Hwnd if word else app.Hwnd)'
            if previous.count(before) != 1 or previous.replace(before, after) != current: return False
        elif name == 'office_action_native.py':
            a, b = ast.parse(previous), ast.parse(current)
            for tree in (a, b):
                tree.body = [node for node in tree.body if not (isinstance(node, ast.FunctionDef) and node.name in allowed)]
            if ast.dump(a, include_attributes=False) != ast.dump(b, include_attributes=False): return False
        elif name == 'office_edit.py':
            if previous != current and not _reviewed_filter_edit_compatible(previous, current): return False
        elif name == 'windows_access.py':
            if previous != current and not _reviewed_mixed_document_guard_compatible(previous, current): return False
        elif previous != current: return False
    return True


def _recovery_ancestors(root):
    from . import office_action_batch as batch
    ancestors = set()
    for _ in range(16):
        root, manifest = batch._load(root)
        origin = manifest.get('origin', {})
        if origin.get('kind') not in {'preflight', 'saved_recheck'}: return ancestors
        parent = safe_root(origin['root'])
        if parent in ancestors: raise ValueError('office_action_recovery_cycle')
        ancestors.add(parent); root = parent
    raise ValueError('office_action_recovery_depth')


def _recheck_compatible(compatibility, old_fingerprint):
    """Authenticate a prior read-only worker, never a writer fingerprint."""
    if type(compatibility) is not dict or set(compatibility) != {'source_map', 'execution_fingerprint'}:
        return False
    if compatibility['execution_fingerprint'] != old_fingerprint:
        return False
    path = safe_root(compatibility['source_map'])
    mapping = read_record(path)
    base_names = {'office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
                  'office_edit.py', 'office_source.py', 'windows_access.py'}
    readonly_names = {'office_action_recheck.py', 'office_action_recheck_host.py'}
    if type(mapping) is not dict or set(mapping) != base_names | readonly_names:
        return False
    base_map = {name: mapping[name] for name in base_names}
    base_fingerprint = digest(base_map)
    if digest({'base': base_fingerprint, **{name: mapping[name] for name in readonly_names}}) != old_fingerprint:
        return False
    for name in readonly_names:
        previous = (path.parent / name).read_bytes()
        current = (Path(__file__).parent / name).read_bytes()
        if sha256(previous).hexdigest() != mapping[name] or previous != current:
            return False
    base_path = path.with_name('base-source-map.json')
    if read_record(base_path) != base_map:
        return False
    return _reviewed_excel_compatible({'source_map': str(base_path), 'execution_fingerprint': base_fingerprint},
                                      base_fingerprint, word=True)


def backend(task_root=None):
    from .office_action_host import execution_fingerprint
    from .office_action_recheck_host import RecheckSupervisedBackend, recheck_fingerprint
    # Promotions append a fingerprint-specific record; historical releases stay intact.
    versioned = STORE / ('release-' + fingerprint() + '.json')
    present = versioned.exists() or versioned.is_symlink() or (hasattr(versioned, 'is_junction') and versioned.is_junction())
    release = read_record(versioned if present else STORE / 'release.json')
    if set(release) != {'fingerprint', 'evidence', 'review_sha256', 'operations'} or release['fingerprint'] != fingerprint():
        raise ValueError('office_action_release_changed')
    if set(release['operations']) != {'xlsx_sort', 'xlsx_filter', 'word_table_align'}:
        raise ValueError('office_action_release_incomplete')
    if not isinstance(release['evidence'], list) or len(release['evidence']) < 3:
        raise ValueError('office_action_release_evidence_missing')
    if {r.get('kind') for r in release['evidence']} != {'review', 'tests', 'native'} or len(release['evidence']) != 3:
        raise ValueError('office_action_release_evidence_invalid')
    payloads, hashes = {}, {}
    for record in release['evidence']:
        if set(record) != {'path', 'sha256', 'kind'}: raise ValueError('office_action_release_evidence_invalid')
        path = safe_root(record['path'])
        if not path.is_file() or sha256(path.read_bytes()).hexdigest() != record['sha256']:
            raise ValueError('office_action_release_evidence_changed')
        payloads[record['kind']] = read_record(path)
        hashes[record['kind']] = record['sha256']
    review, tests, native = (payloads[k] for k in ('review', 'tests', 'native'))
    if (review.get('fingerprint') != release['fingerprint'] or review.get('approved') is not True
            or hashes['review'] != release['review_sha256'] or not review.get('reviewer')
            or review.get('tests_sha256') != hashes['tests'] or review.get('native_sha256') != hashes['native']):
        raise ValueError('office_action_release_review_invalid')
    if (tests.get('fingerprint') != release['fingerprint'] or tests.get('exit_code') != 0
            or not _qualification_test_files(tests.get('files')) or type(tests.get('passed')) is not int or tests['passed'] <= 0):
        raise ValueError('office_action_release_tests_invalid')
    log = safe_root(tests['log']['path'])
    if sha256(log.read_bytes()).hexdigest() != tests['log']['sha256']:
        raise ValueError('office_action_release_tests_changed')
    summary = log.read_text(encoding='utf-8-sig')
    if not re.search(rf'\b{tests["passed"]} passed\b', summary) or re.search(r'\b[1-9][0-9]* (failed|error)', summary):
        raise ValueError('office_action_release_tests_failed')
    from .office_action_native import NativeBackend
    from . import office_action_batch as batch
    operations, receipts = set(), []
    if not {'batches', 'receipts_sha256'} <= set(native) <= {'batches', 'receipts_sha256', 'excel_compatibility', 'word_compatibility', 'recheck_compatibility'} or not native['batches']:
        raise ValueError('office_action_release_native_invalid')
    for root in native['batches']:
        path = safe_root(root)
        view = batch.inspect(path, NativeBackend())
        manifest = read_record(path / 'manifest.json')
        # A pilot may retain an unstarted/failed later step; only authenticated
        # completed prefixes qualify their own actions, never the failed action.
        for index, step in enumerate(manifest['steps'][:view['next_index']]):
            folder = path / ('step-%02d' % index)
            receipt = read_record(folder / 'receipt.json')
            worker = read_record(folder / 'worker-result.json')
            request = read_record(folder / 'worker-request.json')
            executed = request.get('execution_fingerprint')
            route = receipt['verification'].get('route')
            compatible = (step['op'] in {'xlsx_sort', 'xlsx_filter'}
                          and _reviewed_excel_compatible(native.get('excel_compatibility'), executed))
            if route == 'wps_readonly_recheck_pywin32':
                prior = safe_root(receipt['verification']['prior']['root'])
                original = read_record(prior / 'worker-request.json')
                old_outcome = read_record(prior / 'native-outcome.json')
                compatible = (step['op'] == 'word_table_align'
                              and (executed == recheck_fingerprint() or _recheck_compatible(native.get('recheck_compatibility'), executed))
                              and request.get('prior_dir') == str(prior)
                              and original.get('step') == step and original.get('source') == request.get('source')
                              and old_outcome == {'state': 'unknown', 'code': 'office_action_package_changed:docProps/app.xml'}
                              and _reviewed_excel_compatible(native.get('word_compatibility'), original.get('execution_fingerprint'), word=True))
            if (worker != {'state': 'verified', 'result': {k: receipt[k] for k in ('path', 'sha256', 'verification')},
                           'execution_fingerprint': executed}
                    or request['step'] != step
                    or (not compatible if route == 'wps_readonly_recheck_pywin32'
                        else executed != execution_fingerprint() and not compatible)
                    or route not in {'wps_object_model_pywin32', 'wps_readonly_recheck_pywin32'}):
                raise ValueError('office_action_release_native_invalid')
            operations.add(step['op']); receipts.append(digest(receipt))
    if operations != set(release['operations']) or digest(receipts) != native['receipts_sha256']:
        raise ValueError('office_action_release_native_incomplete')
    if task_root is not None:
        from .office_workflow import _owner
        target = safe_root(task_root)
        runs = STORE / 'runs'
        runs.mkdir(parents=True, exist_ok=True)
        current = {'root': str(target), 'fingerprint': release['fingerprint'],
                   'manifest_sha256': digest(read_record(target / 'manifest.json'))}
        ident = digest(str(target))
        with _owner(STORE):
            current_ancestors = _recovery_ancestors(target)
            states = []
            for path in runs.glob('*.json'):
                prior = read_record(path)
                if prior['fingerprint'] != release['fingerprint']: continue
                previous = safe_root(prior['root'])
                if digest(read_record(previous / 'manifest.json')) != prior['manifest_sha256']:
                    raise ValueError('office_action_release_run_changed')
                state = batch.inspect(previous, NativeBackend())['state'] if previous != target else None
                states.append((previous, state))
            resolved = set()
            for previous, state in states:
                if state == 'complete': resolved.update(_recovery_ancestors(previous))
            for previous, state in states:
                if previous == target: continue
                if state != 'complete' and previous not in current_ancestors and previous not in resolved:
                    raise ValueError('office_action_release_pending_or_failed')
            marker = runs / (ident + '.json')
            if marker.exists():
                if read_record(marker) != current: raise ValueError('office_action_release_run_changed')
            else:
                write_new(marker, current)
    return RecheckSupervisedBackend(pilot=True)
