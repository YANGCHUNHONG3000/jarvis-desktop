"""Export historical desktop captures as inputs to a separate, fresh task.

This is diagnostic evidence export, never continuation eligibility. Failed and
unsealed runs retain their status. No native, model, network or UI client starts.
"""
from hashlib import sha256
import json
import re
from pathlib import Path

from . import dsh_native_tasks as tasks
from . import dsh_native_agent_desktop as desktop
from .dsh_native_gateway import encoded
from .computer import write_new

KIND = 'read_only_capture_source'
PROJECTION_VERSION = 3
SUPPORTED_PROJECTIONS = (2, 3)
MAX_NODES = 40
MAX_CAPTURES = 8
MAX_CAPTURE_BYTES = 8192
_CODE = re.compile(r'[a-zA-Z0-9_]{1,140}\Z')
_NODE_FIELDS = ('ref_id', 'name', 'role', 'role_description', 'value', 'states',
                'available_actions', 'checked', 'selected', 'expanded', 'enabled',
                'focused', 'visible', 'readonly')


def _fail(code):
    raise ValueError('native_capture_' + code)


def _inventory(root):
    """An exact inventory, including metadata; refuse aliases and oversized trees."""
    root = tasks._physical(root)
    tasks.guard_tree(root)
    pending, result = [root], {}
    while pending:
        path = tasks._physical(pending.pop())
        if path.is_dir():
            pending.extend(path.iterdir())
        else:
            stat = path.stat()
            raw = tasks._bytes(path)
            if (stat.st_size, stat.st_mtime_ns) != (path.stat().st_size, path.stat().st_mtime_ns):
                _fail('source_changed_during_read')
            result[path.relative_to(root).as_posix()] = {
                'sha256': sha256(raw).hexdigest(), 'size': len(raw), 'mtime_ns': stat.st_mtime_ns}
        if len(pending) + len(result) > 2000:
            _fail('inventory_limit')
    return dict(sorted(result.items()))


def _code(value):
    return value if type(value) is str and _CODE.fullmatch(value) else None


def _metadata(path):
    artifact = tasks._artifact(path)
    return {**artifact, 'mtime_ns': Path(artifact['path']).stat().st_mtime_ns}


def _scalar(value):
    if value is None or type(value) in (bool, int, float):
        return value, False
    if type(value) is str:
        return value[:256], len(value) > 256
    if type(value) is list and all(type(item) in (str, bool, int) for item in value):
        projected = [item[:256] if type(item) is str else item for item in value[:24]]
        return projected, len(value) > 24 or any(type(item) is str and len(item) > 256 for item in value)
    return None, True


def _node(node):
    result, omitted = {}, []
    for key in _NODE_FIELDS:
        if key in node:
            result[key], truncated = _scalar(node[key])
            if truncated:
                omitted.append(key)
    if omitted:
        result['truncated_fields'] = omitted
    return result


def _tree(node):
    pending, rows, total = [(node, [])], [], 0
    while pending:
        current, location = pending.pop()
        if type(current) is not dict or type(current.get('children', [])) is not list:
            _fail('snapshot_tree_invalid')
        total += 1
        if total > 20000:
            _fail('snapshot_tree_limit')
        if len(rows) < MAX_NODES:
            rows.append({'location': location, **_node(current)})
        children = current.get('children', [])
        pending.extend((child, location + [index]) for index, child in reversed(list(enumerate(children))))
    return {'nodes': rows, 'total_nodes': total, 'omitted_nodes': total - len(rows),
            'projection_complete': total == len(rows) and not any('truncated_fields' in row for row in rows)}


def _proofs(folder, task_folder, inventory):
    # The full manifest retains EVERY original file's SHA/size/mtime. Keep only
    # the primary proof hashes in model input, avoiding repeated large manifests.
    names = ('after.json', 'verification.json') if (folder / 'after.json').exists() else ('decision.json',)
    return {str((folder / name).relative_to(task_folder).as_posix()):
            inventory[(folder / name).relative_to(task_folder).as_posix()]['sha256']
            for name in names if (folder / name).exists()}


def _project(root, inventory):
    captures, actions, refused = [], [], []
    folders = sorted((p for p in (root / 'agent-desktop').iterdir() if p.is_dir()),
                     key=lambda p: tasks._json(p / 'order.json')['order'])
    if len(folders) > 128:
        _fail('call_projection_limit')
    for folder in folders:
        before, decision = tasks._json(folder / 'before.json'), tasks._json(folder / 'decision.json')
        name = before['name'].removeprefix(desktop.PREFIX)
        proofs = _proofs(folder, root.parent, inventory)
        primary = folder / ('after.json' if (folder / 'after.json').exists() else 'decision.json')
        base = {'call_id': folder.name, 'tool': name, 'proof_files': proofs,
                'evidence_file_mtime_ns': inventory[primary.relative_to(root.parent).as_posix()]['mtime_ns']}
        if decision.get('ok') is False:
            refused.append({**base, 'delivery': 'none', 'unknown': False, 'error': _code(decision.get('error')),
                            'requested_surface': before.get('arguments', {}).get('surface')})
            continue
        actual, after, receipt = (tasks._json(folder / key) for key in ('actual.json', 'after.json', 'receipt.json'))
        envelope = desktop._envelope(after['result'])
        data = envelope.get('data', {})
        base['window_id'] = actual['window']['id']
        if name in desktop.READS:
            row = {**base, 'verified': receipt.get('verified'), 'unknown': False,
                   'surface': before['arguments'].get('surface', 'window')}
            if receipt.get('verified') is not True:
                row.update(read_failed=True, delivery='none', error=_code(envelope.get('error', {}).get('code')))
            elif name == 'desktop_snapshot':
                row.update(snapshot_id=data.get('snapshot_id'), source_complete=data.get('complete'),
                           **_tree(data['tree']))
            else:
                # get/is may use cached state. Export only original scalar fields,
                # explicitly without a fresh-observation or foreground guarantee.
                row['cached_read_possible'] = True
                row['fields'] = _node(data)
            captures.append(row)
        elif receipt.get('verified') is not True:
            refused.append({**base, 'delivery': 'none', 'unknown': False,
                            'error': _code(envelope.get('error', {}).get('code'))})
        else:
            row = {**base, 'verified': receipt.get('verified'), 'unknown': False,
                   'target': _node(actual['node']), 'native_noop': receipt.get('native_noop', False),
                   'semantic_key_sha256': sha256(encoded(actual.get('semantic'))).hexdigest()}
            if 'noop_result' in decision:
                row['semantic_noop'] = True
            if type(data.get('post_state')) is dict:
                row['post_state'] = _node(data['post_state'])
            if (folder / 'verification.json').exists():
                row['post_state'] = _node(tasks._json(folder / 'verification.json')['post_state'])
            actions.append(row)
    # Repeated observations are historical evidence, not additional task input.
    # Keep the latest of each surface/tool/window; all originals remain hashed.
    latest = {}
    for row in captures:
        latest[(row['window_id'], row['tool'], row['surface'])] = row
    compact = list(latest.values())[-MAX_CAPTURES:]
    omitted = len(captures) - len(compact)
    return {'captures': compact, 'verified_action_facts': actions,
            'explicit_refusals': refused, 'omitted_captures': omitted}


def _source(run_root):
    root = tasks._physical(run_root)
    if root.name != 'run' or not tasks._ID.fullmatch(root.parent.name):
        _fail('production_task_required')
    initial = _inventory(root.parent)
    record = tasks.NativeTaskStore(root.parent.parent)._submission(root.parent.name)
    if record.get('run_root') != str(root) or not record.get('agent_desktop_scope'):
        _fail('desktop_submission_required')
    claim = tasks._json(root.parent / 'execution-claim.json')
    if claim != {'id': record['id'], 'automatic_replay': False, 'submission_sha256': sha256(encoded(record)).hexdigest()}:
        _fail('execution_claim_invalid')
    terminal, supervisor = tasks._json(root.parent / 'terminal.json'), tasks._json(root / 'supervisor-result.json')
    if (terminal.get('status') not in {'execution_completed', 'paused', 'failed'}
            or supervisor.get('owned_process_tree_closed') is not True
            or supervisor.get('timed_out') is not False or supervisor.get('blocked') is not False
            or type(supervisor.get('exit_code')) is not int):
        _fail('closed_terminal_required')
    config = tasks._json(root / 'profile-input.json')
    if config.get('workspaceRoot') != record['workspace'] or not config.get('agentDesktop'):
        _fail('configuration_changed')
    transport = tasks._json(root / 'gateway/transport.json')
    if transport.get('max_calls') != record['max_calls']:
        _fail('call_budget_changed')
    reservations = []
    # Unlike the normal preflight-parent inspector, diagnostics must NEVER skip
    # an incomplete paid call merely because a blocked gateway exists.
    for folder in (root / 'gateway').glob('call-*'):
        if not folder.is_dir() or not (folder / 'response.json').is_file() or (folder / 'failed.json').exists():
            _fail('model_call_incomplete')
        response = tasks._json(folder / 'response.json')
        reservation = response.get('ledger', {}).get('reservation_id')
        if not reservation:
            _fail('paid_receipt_missing')
        reservations.append(reservation)
    metrics = tasks._calls(root, supervisor, preflight_parent=True)
    if metrics['paid_calls'] != metrics['model_calls'] or metrics['paid_calls'] != len(reservations):
        _fail('paid_calls_incomplete')
    blocked = tasks._json(root / 'gateway/blocked.json') if (root / 'gateway/blocked.json').exists() else None
    if blocked is not None and blocked != {'reason': 'model_call_failed_no_replay', 'automatic_replay': False}:
        _fail('gateway_failure_not_diagnostic')
    workspace = tasks._physical(record['workspace'])
    tasks._tools(root, workspace, agent_allow_unsealed=True)
    actor = desktop.inspect_agent_desktop(root, config['agentDesktop'], allow_unsealed=True)
    if actor.get('ok') is not True or actor.get('errors') or actor.get('metrics', {}).get('unknown') != 0:
        _fail('desktop_evidence_invalid')
    if actor.get('scope') != record['agent_desktop_scope']:
        _fail('desktop_approval_changed')
    dependencies = []
    proof = record.get('agent_desktop_resume')
    if proof:
        # _submission validated the complete original parent pause proof/claim.
        # Freeze its current full inventory as an additional dependency too.
        from .dsh_native_agent_pause import _claim_path
        parent = tasks._physical(proof['source'])
        dependencies.append({'root': str(parent.parent), 'files': _inventory(parent.parent)})
        dependencies.append({'file': _metadata(_claim_path(parent))})
        if tasks._json(root / 'agent-desktop-continuation.json') != proof:
            _fail('parent_proof_changed')
    projected = _project(root, initial)
    if _inventory(root.parent) != initial:
        _fail('source_changed_during_inspection')
    summary = {'task_id': record['id'], 'run_root': str(root), 'status': terminal['status'],
               'original_error': _code(terminal.get('error')), 'exit_code': supervisor['exit_code'],
               'gateway_blocked': blocked, 'unsealed': not (root / 'agent-desktop/seal.json').exists(),
               'metrics': metrics, 'desktop_metrics': actor['metrics'], 'reservations': reservations,
               'inventory': initial, 'dependencies': dependencies}
    view = {k: summary[k] for k in ('task_id', 'run_root', 'status', 'original_error', 'exit_code',
                                  'unsealed', 'metrics')}
    view.update(inventory_sha256=sha256(encoded(initial)).hexdigest(),
                windows=record['agent_desktop_scope']['windows'], **projected)
    return summary, view


def _collect(run_paths, projection_version=PROJECTION_VERSION):
    if type(projection_version) is not int or projection_version not in SUPPORTED_PROJECTIONS:
        _fail('projection_version_invalid')
    if type(run_paths) not in (list, tuple) or not 1 <= len(run_paths) <= 2:
        _fail('one_or_two_sources_required')
    roots = sorted(tasks._physical(path) for path in run_paths)
    if len(set(roots)) != len(roots):
        _fail('duplicate_source')
    sources, views, reservations = [], [], set()
    for root in roots:
        summary, view = _source(root)
        if reservations.intersection(summary['reservations']):
            _fail('duplicate_paid_receipt')
        reservations.update(summary['reservations'])
        sources.append(summary)
        views.append(view)
    if projection_version == 3:
        # Facts precede bounded control snapshots in the readable input. Version
        # two retains its original ordering and byte serialization on inspection.
        views = [{**{key: view[key] for key in ('task_id', 'run_root', 'status')},
                  'verified_action_facts': view['verified_action_facts'],
                  **{key: value for key, value in view.items()
                     if key not in {'task_id', 'run_root', 'status', 'verified_action_facts'}}}
                 for view in views]
    captures = {'schema': 1, 'kind': KIND, 'projection_version': projection_version, 'historical_evidence_only': True,
                'timestamp_basis': 'original_proof_file_mtime_ns_not_capture_clock',
                'source_status_changed': False, 'continuation_eligibility': False,
                'semantic_goal_success': None, 'menu_contents_verified': False,
                'foreground_guarantee': False, 'sources': views}
    # Keep all action facts and original proof references. Reduce only snapshot
    # nodes, marking every omitted node, until the input fits its byte budget.
    while len(encoded(captures)) > MAX_CAPTURE_BYTES:
        candidates = [row for view in views for row in view['captures'] if row.get('nodes')]
        if not candidates:
            _fail('compact_projection_limit')
        row = max(candidates, key=lambda value: len(encoded(value['nodes'])))
        row['nodes'].pop()
        row['omitted_nodes'] += 1
        row['projection_complete'] = False
    return sources, captures


def _capture_bytes(captures, projection_version):
    if projection_version == 2:
        # computer.write_new's original json.dump defaults, with no trailing LF.
        return json.dumps(captures, ensure_ascii=False).encode('utf-8')
    raw = (json.dumps(captures, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    lines = raw.decode('utf-8').splitlines()
    # Original dsh-tool-fs defaults: 2000 UTF-16 chars/line, 2000 lines,
    # 51200 selected bytes. Stay comfortably within every independent cap.
    if (len(raw) > 50000 or len(lines) > 1800
            or any(len(line.encode('utf-16-le')) // 2 > 1000 for line in lines)):
        _fail('default_read_artifact_limit')
    return raw


def _unchanged(sources):
    for source in sources:
        if _inventory(Path(source['run_root']).parent) != source['inventory']:
            _fail('source_inventory_changed')
        for dep in source['dependencies']:
            if 'root' in dep:
                if _inventory(dep['root']) != dep['files']:
                    _fail('parent_inventory_changed')
            elif _metadata(dep['file']['path']) != dep['file']:
                _fail('parent_claim_changed')


def _result(manifest_path, sources):
    return {'bundle_path': str(manifest_path), 'manifest_artifact': tasks._artifact(manifest_path),
            'artifacts': [tasks._artifact(manifest_path.parent / 'captures.json')],
            'sources': [{key: row[key] for key in ('task_id', 'run_root', 'status', 'original_error', 'metrics')}
                        for row in sources]}


def _prepare_capture_source(run_paths, new_output_dir):
    """Create a new diagnostic bundle; existing destinations are never reused."""
    sources, captures = _collect(run_paths)
    raw_captures = _capture_bytes(captures, PROJECTION_VERSION)
    destination = tasks._physical(new_output_dir)
    protected = [Path(source['run_root']).parent for source in sources]
    protected += [Path(dep['root']) for source in sources for dep in source['dependencies'] if 'root' in dep]
    if destination.exists() or any(destination.is_relative_to(root) or root.is_relative_to(destination) for root in protected):
        _fail('new_independent_destination_required')
    _unchanged(sources)
    destination.mkdir(parents=True, exist_ok=False)
    with (destination / 'captures.json').open('xb') as stream:
        stream.write(raw_captures)
    manifest = {'schema': 1, 'kind': KIND, 'projection_version': PROJECTION_VERSION, 'sources': sources,
                'capture_artifact': tasks._artifact(destination / 'captures.json')}
    write_new(destination / 'manifest.json', manifest)
    _unchanged(sources)
    return _result(destination / 'manifest.json', sources)


def _inspect_capture_bundle(bundle_path):
    """Revalidate original proofs and exact projection, without changing status."""
    path = tasks._physical(bundle_path)
    if path.name != 'manifest.json':
        _fail('manifest_required')
    manifest = tasks._json(path)
    if (set(manifest) != {'schema', 'kind', 'projection_version', 'sources', 'capture_artifact'}
            or manifest['schema'] != 1 or manifest['kind'] != KIND
            or type(manifest['projection_version']) is not int
            or manifest['projection_version'] not in SUPPORTED_PROJECTIONS):
        _fail('manifest_invalid')
    if set(p.name for p in path.parent.iterdir()) != {'manifest.json', 'captures.json'}:
        _fail('bundle_inventory_changed')
    if tasks._artifact(path.parent / 'captures.json') != manifest['capture_artifact']:
        _fail('capture_bytes_changed')
    _unchanged(manifest['sources'])
    version = manifest['projection_version']
    sources, captures = _collect([source['run_root'] for source in manifest['sources']], version)
    if (sources != manifest['sources']
            or tasks._bytes(path.parent / 'captures.json') != _capture_bytes(captures, version)):
        _fail('source_proof_or_projection_changed')
    _unchanged(sources)
    return _result(path, sources)


def _checked(operation, *args):
    try:
        return operation(*args)
    except (OSError, KeyError, TypeError, IndexError):
        _fail('evidence_incomplete_or_invalid')


def prepare_capture_source(run_paths, new_output_dir):
    """Create a new diagnostic bundle; existing destinations are never reused."""
    return _checked(_prepare_capture_source, run_paths, new_output_dir)


def inspect_capture_bundle(bundle_path):
    """Revalidate original proofs and exact projection, without changing status."""
    return _checked(_inspect_capture_bundle, bundle_path)
