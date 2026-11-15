"""Durable, explicitly approved Office action batches; no Office driver is included.

A claim without a verified receipt is unknown and must never be replayed.
Backends must implement execute(step, source, step_dir, stop) and the read-only
verify(step, source, step_dir, receipt), which must return the literal True.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
import uuid

from .computer import ComputerError, digest, read_record, safe_root, write_new
from .office_workflow import _owner

_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z')
_SHA = re.compile(r'[0-9a-f]{64}\Z')
_CELL = re.compile(r'([A-Z]{1,3})([1-9][0-9]{0,6})\Z')


def _require(condition, code):
    if not condition:
        raise ComputerError(code)


def _file(record):
    _require(type(record) is dict and set(record) == {'id', 'path', 'sha256'}, 'batch_source_invalid')
    _require(type(record['id']) is str and _ID.fullmatch(record['id']), 'batch_source_invalid')
    _require(type(record['path']) is str and Path(record['path']).is_absolute(), 'batch_source_invalid')
    _require(type(record['sha256']) is str and _SHA.fullmatch(record['sha256']), 'batch_source_invalid')
    path = safe_root(record['path'])
    _require(path.is_file() and path.suffix.lower() in {'.xlsx', '.docx'}, 'batch_source_invalid')
    _require(sha256(path.read_bytes()).hexdigest() == record['sha256'], 'batch_source_changed')
    return path


def _column(value):
    result = 0
    for letter in value:
        result = result * 26 + ord(letter) - ord('A') + 1
    return result


def _range(value):
    _require(type(value) is str and len(value) <= 24, 'batch_range_invalid')
    pieces = value.split(':')
    _require(len(pieces) == 2, 'batch_range_invalid')
    matches = [_CELL.fullmatch(x) for x in pieces]
    _require(all(matches), 'batch_range_invalid')
    a, b = matches
    left, right = _column(a[1]), _column(b[1])
    top, bottom = int(a[2]), int(b[2])
    _require(left <= right <= 16384 and top <= bottom <= 1048576, 'batch_range_invalid')
    return left, right


def _manifest(sources, steps, origin=None):
    _require(type(sources) is list and 1 <= len(sources) <= 4, 'batch_sources_invalid')
    _require(type(steps) is list and 1 <= len(steps) <= 8, 'batch_steps_invalid')
    slots = {}
    for source in sources:
        _file(source)
        _require(source['id'] not in slots, 'batch_duplicate_source')
        slots[source['id']] = source
    _require(len({str(safe_root(s['path'])).casefold() for s in sources}) == len(sources), 'batch_duplicate_source')
    ids = set()
    for step in steps:
        _require(type(step) is dict and set(step) == {'id', 'source', 'op', 'args'}, 'batch_step_invalid')
        _require(type(step['id']) is str and _ID.fullmatch(step['id']) and step['id'] not in ids, 'batch_step_invalid')
        ids.add(step['id'])
        _require(type(step['source']) is str and step['source'] in slots, 'batch_step_invalid')
        op, args = step['op'], step['args']
        _require(type(op) is str and type(args) is dict, 'batch_step_invalid')
        ext = Path(slots[step['source']]['path']).suffix.lower()
        if op in {'xlsx_sort', 'xlsx_filter'}:
            expected = {'sheet', 'range', 'key', 'order', 'header'} if op == 'xlsx_sort' else {'sheet', 'range', 'field', 'value'}
            _require(ext == '.xlsx' and set(args) == expected, 'batch_args_invalid')
            _require(type(args['sheet']) is str and 1 <= len(args['sheet']) <= 31 and not any(c in args['sheet'] for c in '[]:*?/\\'), 'batch_args_invalid')
            left, right = _range(args['range'])
            field = args['key' if op == 'xlsx_sort' else 'field']
            _require(type(field) is str and re.fullmatch(r'[A-Z]{1,3}', field) and left <= _column(field) <= right, 'batch_args_invalid')
            if op == 'xlsx_sort':
                _require(args['order'] in ('ascending', 'descending') and type(args['header']) is bool, 'batch_args_invalid')
            else:
                value = args['value']
                _require(type(value) in (str, int, float, bool) and (type(value) is not str or len(value) <= 500), 'batch_args_invalid')
                if type(value) is float:
                    import math
                    _require(math.isfinite(value), 'batch_args_invalid')
        elif op == 'word_table_align':
            _require(ext == '.docx' and set(args) == {'table_index', 'alignment'}, 'batch_args_invalid')
            _require(type(args['table_index']) is int and 0 <= args['table_index'] < 1000 and args['alignment'] in ('center', 'left', 'right'), 'batch_args_invalid')
        else:
            raise ComputerError('batch_operation_invalid')
    result = {'schema': 1, 'sources': deepcopy(sources), 'steps': deepcopy(steps)}
    if origin is not None:
        _validate_origin(origin, sources, steps)
        result['origin'] = deepcopy(origin)
    return result


def prepare(parent, sources, steps, *, origin=None):
    manifest = _manifest(sources, steps, origin)
    parent = safe_root(parent)
    _require(parent.is_dir(), 'batch_parent_invalid')
    root = parent / ('office-batch-' + uuid.uuid4().hex)
    root.mkdir()
    write_new(root / 'manifest.json', manifest)
    return {'root': str(root), 'manifest_sha256': digest(manifest), 'manifest': deepcopy(manifest)}


def _load(root):
    root = safe_root(root)
    _require(root.is_dir() and re.fullmatch(r'office-batch-[0-9a-f]{32}', root.name), 'batch_root_invalid')
    manifest = read_record(root / 'manifest.json')
    _require(type(manifest) is dict and set(manifest) in ({'schema', 'sources', 'steps'}, {'schema', 'sources', 'steps', 'origin'}) and manifest['schema'] == 1, 'batch_manifest_invalid')
    _require(_manifest(manifest['sources'], manifest['steps'], manifest.get('origin')) == manifest, 'batch_manifest_invalid')
    return root, manifest


def approve(root, manifest_sha256):
    root = safe_root(root)
    with _owner(root):
        root, manifest = _load(root)
        _require(type(manifest_sha256) is str and manifest_sha256 == digest(manifest), 'batch_approval_mismatch')
        approval = {'manifest_sha256': manifest_sha256}
        path = root / 'approval.json'
        if path.exists():
            _require(read_record(path) == approval, 'batch_approval_changed')
        else:
            write_new(path, approval)
        return approval


def _inspect(root, manifest, backend):
    manifest_sha = digest(manifest)
    approval = root / 'approval.json'
    if not approval.exists():
        return {'state': 'review', 'manifest_sha256': manifest_sha, 'outputs': deepcopy(manifest['sources']), 'next_index': 0}
    _require(read_record(approval) == {'manifest_sha256': manifest_sha}, 'batch_approval_changed')
    records = {r['id']: deepcopy(r) for r in manifest['sources']}
    previous = None
    steps = manifest['steps']
    for index, step in enumerate(steps):
        folder = root / ('step-%02d' % index)
        claim_path, receipt_path = folder / 'claim.json', folder / 'receipt.json'
        if not folder.exists():
            _require(not any((root / ('step-%02d' % i)).exists() for i in range(index + 1, len(steps))), 'batch_history_invalid')
            return {'state': 'ready', 'manifest_sha256': manifest_sha, 'outputs': list(records.values()), 'next_index': index}
        _require(safe_root(folder).parent == root and folder.is_dir(), 'batch_history_invalid')
        if not claim_path.exists():
            _require(not receipt_path.exists() and not any((root / ('step-%02d' % i)).exists() for i in range(index + 1, len(steps))), 'batch_history_invalid')
            return {'state': 'unknown', 'manifest_sha256': manifest_sha, 'outputs': list(records.values()), 'next_index': index}
        source = records[step['source']]
        claim = {'manifest_sha256': manifest_sha, 'index': index, 'step': step, 'source': source, 'previous_receipt_sha256': previous}
        _require(read_record(claim_path) == claim, 'batch_claim_changed')
        if (folder / 'failure.json').exists():
            _require(read_record(folder / 'failure.json') == {'claim_sha256': digest(claim), 'state': 'unknown'}, 'batch_history_invalid')
            _require(not any((root / ('step-%02d' % i)).exists() for i in range(index + 1, len(steps))), 'batch_history_invalid')
            return {'state': 'unknown', 'manifest_sha256': manifest_sha, 'outputs': list(records.values()), 'next_index': index}
        if not receipt_path.exists():
            _require(not any((root / ('step-%02d' % i)).exists() for i in range(index + 1, len(steps))), 'batch_history_invalid')
            return {'state': 'unknown', 'manifest_sha256': manifest_sha, 'outputs': list(records.values()), 'next_index': index}
        receipt = read_record(receipt_path)
        if index == 0 and manifest.get('origin', {}).get('kind') == 'saved_recheck':
            _saved_output_matches(manifest['origin'], receipt)
        _check_receipt(step, source, folder, claim, receipt, backend)
        for original in manifest['sources']:
            _file(original)
        records[step['source']] = {'id': step['source'], 'path': receipt['path'], 'sha256': receipt['sha256']}
        previous = digest(receipt)
    return {'state': 'complete', 'manifest_sha256': manifest_sha, 'outputs': list(records.values()), 'next_index': len(steps)}


def _origin_inventory(root, manifest):
    paths = {safe_root(path) for path in root.rglob('*.json')}
    _require(len(paths) <= 1000 and all(root in path.parents for path in paths), 'batch_origin_invalid')
    paths.update(safe_root(source['path']) for source in manifest['sources'])
    for path in root.glob('step-*/receipt.json'):
        receipt = read_record(path)
        _require(type(receipt) is dict and type(receipt.get('path')) is str, 'batch_origin_invalid')
        paths.add(safe_root(receipt['path']))
    for path in root.glob('step-*/native-request.json'):
        request = read_record(path)
        _require(type(request) is dict and type(request.get('path')) is str, 'batch_origin_invalid')
        output = safe_root(request['path'])
        _require(output.parent == safe_root(path.parent), 'batch_origin_invalid')
        if output.exists():
            paths.add(output)
    if 'origin' in manifest:
        inherited = manifest['origin']
        _require(type(inherited) is dict and type(inherited.get('files')) is list, 'batch_origin_invalid')
        for entry in inherited['files']:
            _require(type(entry) is dict and set(entry) == {'path', 'sha256'}, 'batch_origin_invalid')
            paths.add(safe_root(entry['path']))
    return [{'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}
            for path in sorted(paths, key=lambda p: str(p).casefold())]


class _EvidenceOnly:
    def verify(self, *args):
        return True


def _preflight(root, manifest, backend):
    """Prove the current claim failed before the native write intent."""
    view = _inspect(root, manifest, backend)
    _require(view['state'] == 'unknown', 'batch_preflight_not_unknown')
    index = view['next_index']
    folder = root / ('step-%02d' % index)
    required = ('claim.json', 'failure.json', 'worker-request.json', 'worker-result.json',
                'native-request.json', 'native-outcome.json')
    _require(folder.is_dir() and all((folder / name).is_file() for name in required), 'batch_preflight_evidence_missing')
    names = {path.name for path in folder.iterdir()}
    _require('native-intent.json' not in names and 'receipt.json' not in names, 'batch_preflight_effect_unknown')
    step = manifest['steps'][index]
    source = next(record for record in view['outputs'] if record['id'] == step['source'])
    claim = read_record(folder / 'claim.json')
    _require(read_record(folder / 'failure.json') == {'claim_sha256': digest(claim), 'state': 'unknown'}, 'batch_preflight_evidence_changed')
    worker = read_record(folder / 'worker-request.json')
    _require(type(worker) is dict and set(worker) == {'step', 'source', 'execution_fingerprint'}
             and worker['step'] == step and worker['source'] == source
             and type(worker['execution_fingerprint']) is str and _SHA.fullmatch(worker['execution_fingerprint']), 'batch_preflight_evidence_changed')
    result = read_record(folder / 'worker-result.json')
    outcome = read_record(folder / 'native-outcome.json')
    for record in (result, outcome):
        _require(type(record) is dict and set(record) == {'state', 'code'} and record['state'] == 'failed'
                 and type(record['code']) is str and 0 < len(record['code']) <= 100, 'batch_preflight_evidence_changed')
    output = folder / ('native-output' + Path(source['path']).suffix.lower())
    expected = {'schema': 1, 'step': step, 'source': source, 'path': str(output)}
    _require(read_record(folder / 'native-request.json') == expected, 'batch_preflight_evidence_changed')
    _require(safe_root(output).parent == folder and output.is_file()
             and sha256(output.read_bytes()).hexdigest() == source['sha256'], 'batch_preflight_copy_changed')
    _file(source)
    return view


def _saved_candidate(root, manifest, backend):
    """Authenticate a saved candidate with unknown effect and no success receipt."""
    view = _inspect(root, manifest, backend)
    _require(view['state'] == 'unknown', 'batch_saved_not_unknown')
    index = view['next_index']
    folder = root / ('step-%02d' % index)
    required = ('claim.json', 'failure.json', 'worker-request.json', 'worker-result.json',
                'native-request.json', 'native-intent.json', 'native-outcome.json')
    _require(folder.is_dir() and all((folder / name).is_file() for name in required), 'batch_saved_evidence_missing')
    _require('receipt.json' not in {p.name for p in folder.iterdir()}, 'batch_saved_receipt_present')
    step = manifest['steps'][index]
    source = next(item for item in view['outputs'] if item['id'] == step['source'])
    claim = read_record(folder / 'claim.json')
    _require(read_record(folder / 'failure.json') == {'claim_sha256': digest(claim), 'state': 'unknown'}, 'batch_saved_evidence_changed')
    worker = read_record(folder / 'worker-request.json')
    _require(type(worker) is dict and set(worker) == {'step', 'source', 'execution_fingerprint'}
             and worker['step'] == step and worker['source'] == source
             and type(worker['execution_fingerprint']) is str and _SHA.fullmatch(worker['execution_fingerprint']), 'batch_saved_evidence_changed')
    result, outcome = read_record(folder / 'worker-result.json'), read_record(folder / 'native-outcome.json')
    _require(type(result) is dict and set(result) == {'state', 'code'} and result['state'] == 'failed'
             and type(result['code']) is str and 0 < len(result['code']) <= 100, 'batch_saved_evidence_changed')
    _require(type(outcome) is dict and set(outcome) == {'state', 'code'} and outcome['state'] == 'unknown'
             and type(outcome['code']) is str and 0 < len(outcome['code']) <= 100, 'batch_saved_evidence_changed')
    output = folder / ('native-output' + Path(source['path']).suffix.lower())
    request_path = folder / 'native-request.json'
    _require(read_record(request_path) == {'schema': 1, 'step': step, 'source': source, 'path': str(output)}, 'batch_saved_evidence_changed')
    _require(read_record(folder / 'native-intent.json') == {'schema': 1, 'request_sha256': sha256(request_path.read_bytes()).hexdigest(),
             'route': 'wps_object_model_pywin32'}, 'batch_saved_evidence_changed')
    _require(safe_root(output).parent == folder and output.is_file(), 'batch_saved_output_missing')
    before, output_sha = _file(source), sha256(output.read_bytes()).hexdigest()
    from .office_action_native import validate_result
    validate_result(before, output, step)
    _require(sha256(output.read_bytes()).hexdigest() == output_sha, 'batch_saved_output_changed')
    _file(source)
    return view


def _validate_origin(origin, sources, steps=None):
    _require(type(origin) is dict and set(origin) in ({'root', 'files'}, {'root', 'files', 'kind', 'index'}) and type(origin['root']) is str and type(origin['files']) is list, 'batch_origin_invalid')
    root = safe_root(origin['root'])
    _require(root.is_dir() and re.fullmatch(r'office-batch-[0-9a-f]{32}', root.name), 'batch_origin_invalid')
    manifest = read_record(root / 'manifest.json')
    _require(type(manifest) is dict and set(manifest) in ({'schema', 'sources', 'steps'}, {'schema', 'sources', 'steps', 'origin'}) and manifest['schema'] == 1, 'batch_origin_invalid')
    _manifest(manifest['sources'], manifest['steps'])
    _require(_origin_inventory(root, manifest) == origin['files'], 'batch_origin_changed')
    if 'kind' in origin:
        _require(origin['kind'] in {'preflight', 'saved_recheck'} and type(origin['index']) is int, 'batch_origin_invalid')
        view = (_preflight(root, manifest, _EvidenceOnly()) if origin['kind'] == 'preflight'
                else _saved_candidate(root, manifest, _EvidenceOnly()))
        _require(view['next_index'] == origin['index'] and view['outputs'] == sources and steps == manifest['steps'][origin['index']:], 'batch_origin_outputs_changed')
    else:
        view = _inspect(root, manifest, _EvidenceOnly())
        _require(view['state'] == 'complete' and view['outputs'] == sources, 'batch_origin_outputs_changed')
    _require(_origin_inventory(root, manifest) == origin['files'], 'batch_origin_changed')


def capture_origin(root, sources, backend):
    """Freeze a previously verified batch and its inherited evidence, without writes."""
    root = safe_root(root)
    with _owner(root):
        root, manifest = _load(root)
        view = _inspect(root, manifest, backend)
        _require(view['state'] == 'complete' and view['outputs'] == sources, 'batch_origin_outputs_changed')
        origin = {'root': str(root), 'files': _origin_inventory(root, manifest)}
        _validate_origin(origin, sources)
        return origin


def recover_preflight(root, backend, parent, approval_sha):
    """Create one review-only successor without modifying the failed task."""
    root, parent = safe_root(root), safe_root(parent)
    _require(parent == root.parent, 'batch_preflight_parent_invalid')
    with _owner(root):
        root, manifest = _load(root)
        _require(type(approval_sha) is str and approval_sha == digest(manifest), 'batch_approval_mismatch')
        view = _preflight(root, manifest, backend)
        index = view['next_index']
        origin = {'root': str(root), 'files': _origin_inventory(root, manifest), 'kind': 'preflight', 'index': index}
        child_manifest = _manifest(view['outputs'], manifest['steps'][index:], origin)
        child = parent / ('office-batch-' + digest({'preflight_root': str(root), 'manifest_sha256': approval_sha})[:32])
        if child.exists():
            _, existing = _load(child)
            _require(existing == child_manifest, 'batch_preflight_successor_changed')
        else:
            child.mkdir()
            write_new(child / 'manifest.json', child_manifest)
        _validate_origin(origin, view['outputs'], manifest['steps'][index:])
        return {'root': str(child), 'manifest_sha256': digest(child_manifest), 'manifest': deepcopy(child_manifest)}


def recover_saved(root, backend, parent, approval_sha):
    """Create a separately reviewed, read-only recheck of a saved candidate."""
    root, parent = safe_root(root), safe_root(parent)
    _require(parent == root.parent, 'batch_saved_parent_invalid')
    with _owner(root):
        root, manifest = _load(root)
        _require(type(approval_sha) is str and approval_sha == digest(manifest), 'batch_approval_mismatch')
        view = _saved_candidate(root, manifest, backend)
        index = view['next_index']
        origin = {'root': str(root), 'files': _origin_inventory(root, manifest), 'kind': 'saved_recheck', 'index': index}
        child_manifest = _manifest(view['outputs'], manifest['steps'][index:], origin)
        from .office_action_recheck_host import recheck_fingerprint
        child = parent / ('office-batch-' + digest({'saved_root': str(root), 'manifest_sha256': approval_sha,
                                                   'recheck_implementation': recheck_fingerprint()})[:32])
        if child.exists():
            _, existing = _load(child)
            _require(existing == child_manifest, 'batch_saved_successor_changed')
        else:
            child.mkdir()
            write_new(child / 'manifest.json', child_manifest)
        _validate_origin(origin, view['outputs'], manifest['steps'][index:])
        return {'root': str(child), 'manifest_sha256': digest(child_manifest), 'manifest': deepcopy(child_manifest)}


def _saved_output_matches(origin, receipt):
    parent = safe_root(origin['root'])
    folder = parent / ('step-%02d' % origin['index'])
    request = read_record(folder / 'native-request.json')
    output = safe_root(request['path'])
    _require(output.parent == folder and output.is_file() and type(receipt) is dict
             and type(receipt.get('verification')) is dict
             and receipt['verification'].get('route') == 'wps_readonly_recheck_pywin32'
             and receipt.get('sha256') == sha256(output.read_bytes()).hexdigest(), 'batch_saved_output_changed')


def _check_receipt(step, source, folder, claim, receipt, backend):
    _require(type(receipt) is dict and set(receipt) == {'claim_sha256', 'path', 'sha256', 'verification'}, 'batch_receipt_invalid')
    _require(receipt['claim_sha256'] == digest(claim) and type(receipt['verification']) is dict and bool(receipt['verification']), 'batch_receipt_invalid')
    _require(type(receipt['path']) is str and Path(receipt['path']).is_absolute(), 'batch_receipt_invalid')
    output = safe_root(receipt['path'])
    _require(output.parent == folder and output.suffix.lower() == Path(source['path']).suffix.lower(), 'batch_output_invalid')
    _file({'id': source['id'], 'path': str(output), 'sha256': receipt['sha256']})
    _require(output != safe_root(source['path']), 'batch_output_invalid')
    result = {key: deepcopy(receipt[key]) for key in ('path', 'sha256', 'verification')}
    if result['verification'].get('route') == 'wps_readonly_recheck_pywin32':
        from .office_action_recheck import NativeBackend as RecheckBackend
        verifier = RecheckBackend(pilot=False)
    else:
        verifier = backend
    _require(verifier.verify(deepcopy(step), deepcopy(source), folder, result) is True, 'batch_verification_failed')
    _file(source)
    _file({'id': source['id'], 'path': str(output), 'sha256': receipt['sha256']})


def inspect(root, backend):
    root = safe_root(root)
    with _owner(root):
        root, manifest = _load(root)
        return _inspect(root, manifest, backend)


def run(root, backend, *, stop=lambda: False, pause_after_step=False):
    root = safe_root(root)
    with _owner(root):
        root, manifest = _load(root)
        while True:
            view = _inspect(root, manifest, backend)
            if view['state'] == 'complete':
                return view
            _require(view['state'] == 'ready', 'batch_not_ready')
            if stop():
                return {**view, 'state': 'paused'}
            index = view['next_index']
            step = manifest['steps'][index]
            source = next(r for r in view['outputs'] if r['id'] == step['source'])
            recheck = index == 0 and manifest.get('origin', {}).get('kind') == 'saved_recheck'
            if recheck:
                _require(callable(getattr(backend, 'recheck', None)), 'batch_saved_readonly_backend_required')
            previous = None if index == 0 else digest(read_record(root / ('step-%02d' % (index - 1)) / 'receipt.json'))
            folder = root / ('step-%02d' % index)
            folder.mkdir()
            claim = {'manifest_sha256': digest(manifest), 'index': index, 'step': step, 'source': source, 'previous_receipt_sha256': previous}
            write_new(folder / 'claim.json', claim)
            try:
                if recheck:
                    origin = manifest['origin']
                    prior = safe_root(origin['root']) / ('step-%02d' % origin['index'])
                    result = backend.recheck(deepcopy(step), deepcopy(source), folder, prior, stop)
                    _saved_output_matches(origin, result)
                else:
                    result = backend.execute(deepcopy(step), deepcopy(source), folder, stop)
                _require(type(result) is dict and set(result) == {'path', 'sha256', 'verification'}, 'batch_result_invalid')
                receipt = {'claim_sha256': digest(claim), **result}
                _check_receipt(step, source, folder, claim, receipt, backend)
                # Original sources are immutable throughout the batch.
                for original in manifest['sources']:
                    _file(original)
                write_new(folder / 'receipt.json', receipt)
            except Exception:
                write_new(folder / 'failure.json', {'claim_sha256': digest(claim), 'state': 'unknown'})
                raise
            if pause_after_step:
                result = _inspect(root, manifest, backend)
                return {**result, 'state': 'paused' if result['state'] == 'ready' else result['state']}
