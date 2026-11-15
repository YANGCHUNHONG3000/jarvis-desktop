"""Opt-in native DSH bridge over the existing qualified Office/Windows executors.

Executor journals belong to the task. Immutable run mappings and explicit file
prefixes prevent a child's effects from being attributed to its parent. This
module neither plans edits nor implements native automation.
"""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import threading

from .computer import ComputerError, digest, safe_root, write_new
from .dsh_continuation import ContinuationGuard
from .run_lifecycle import _lock, _unlock
from . import dsh_native_office as native_office, dsh_native_scope as capability
from . import dsh_office as office, dsh_direct as direct, dsh_desktop as desktop

CONTRACT = 'native-unified-office-explorer-v1'
OFFICE_TOOLS = deepcopy(native_office.TOOLS)
OFFICE_TOOLS[1]['description'] += ' Each batch must edit exactly one source file; finish remaining files in later batches.'
WINDOWS_TOOLS = deepcopy(direct.DIRECT_TOOL_SPECS)
_MUTATIONS = frozenset({'office_edit', 'desktop_step'})
_TOOL_NAMES = frozenset({'office_observe', 'office_edit', 'desktop_observe', 'desktop_step'})


def _fail(code):
    raise ComputerError('native_task_unified_' + code)


def _read(path):
    path = safe_root(path)
    if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
        _fail('record_invalid')
    value = json.loads(path.read_text('utf-8-sig'))
    if type(value) is not dict:
        _fail('record_invalid')
    return value


def prepare_unified(task, office_scope, windows_scope):
    value = {'schema': 1, 'contract': CONTRACT, 'task': task, 'office': deepcopy(office_scope),
             'windows': deepcopy(windows_scope), 'office_batch_sources': 1}
    value['sha256'] = digest(value)
    return validate_unified(value, task, live=True)


def validate_unified(value, task, *, live=False, stop=lambda: False):
    if (type(value) is not dict or set(value) != {
            'schema', 'contract', 'task', 'office', 'windows', 'office_batch_sources', 'sha256'}
            or type(value['schema']) is not int or value['schema'] != 1
            or value['contract'] != CONTRACT or value['task'] != task
            or type(value['office_batch_sources']) is not int or value['office_batch_sources'] != 1
            or value['sha256'] != digest({k: v for k, v in value.items() if k != 'sha256'})):
        _fail('scope_binding_changed')
    native_office.validate_office(value['office'], task, live=live)
    windows = capability.validate_scope(value['windows'], task, live=live, stop=stop)
    if (not windows['windows'] or windows['browser_hosts'] or windows['sites'] or windows['edge'] is not None
            or windows.get('web_interaction') or any(desktop._window_kind(w) != 'explorer' for w in windows['windows'])):
        _fail('explorer_scope_required')
    return deepcopy(value)


def frozen_scope(approval, prompt):
    validate_unified(approval, approval['task'])
    return {'schema': 1, 'prompt_sha256': digest(prompt), 'approval': deepcopy(approval)}


def _validate_binding(binding):
    if (type(binding) is not dict or set(binding) != {'schema', 'prompt_sha256', 'approval'}
            or type(binding['schema']) is not int or binding['schema'] != 1
            or type(binding['prompt_sha256']) is not str
            or re.fullmatch('[0-9a-f]{64}', binding['prompt_sha256']) is None):
        _fail('binding_changed')
    validate_unified(binding['approval'], binding['approval']['task'])
    return binding


def _entry(path):
    path = safe_root(path)
    return _physical_entry(path)


def _physical_entry(path):
    """A single checked path; only ordinary file evidence is transaction-local."""
    from .dsh_native_verification import verified_call, verification_active
    if path.name != 'lease' and path.is_file() and verification_active():
        return verified_call('native.unified.file-entry', str(path),
                             lambda: _entry_uncached(path), files=(path,))
    return _entry_uncached(path)


def _entry_uncached(path):
    if path.is_dir():
        return {'kind': 'directory'}
    stat = path.stat()
    record = {'kind': 'lease' if path.name == 'lease' else 'file',
              'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns,
              'file_id': [stat.st_dev, stat.st_ino]}
    # Windows byte-range locks prohibit reads through a second descriptor,
    # even in the owning process. Native lease/config checks remain mandatory.
    if path.name != 'lease':
        record['sha256'] = sha256(path.read_bytes()).hexdigest()
    return record


def _inventory(root):
    """Bounded physical file/dir inventory; prefixes include membership and bytes."""
    root = safe_root(root)
    result, pending = {}, list(root.iterdir())
    while pending:
        path = safe_root(pending.pop())
        name = path.relative_to(root).as_posix()
        record = _physical_entry(path)
        if record['kind'] == 'directory':
            name += '/'
            pending.extend(path.iterdir())
        result[name] = record
        if len(result) + len(pending) > 8000:
            _fail('inventory_limit')
    return result


def _check_prefix(root, prefix):
    # Append-only extensions are allowed; do not repeatedly enumerate/hash the
    # entire growing tree to check an old run's fixed, explicit file set.
    root = safe_root(root)
    if type(prefix) is not dict or len(prefix) > 8000:
        _fail('prefix_changed')
    for name, record in prefix.items():
        if (type(name) is not str or not name or '\\' in name or ':' in name
                or PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts
                or PurePosixPath(name).as_posix() != name.rstrip('/')):
            _fail('prefix_changed')
        path = safe_root(root / name)
        if (not path.is_relative_to(root) or not path.exists()
                or _physical_entry(path) != record or name.endswith('/') != path.is_dir()):
            _fail('prefix_changed')


class _PrefixEvidence:
    prefix = None

    def _evidence_paths(self, pattern):
        paths = super()._evidence_paths(pattern)
        return [p for p in paths if self.prefix is None or p.relative_to(self.root).as_posix() in self.prefix]


class _Office(_PrefixEvidence, office.OfficeSession):
    def _goal(self, args, packet, targets):
        goal = super()._goal(args, packet, targets)
        if len(goal['edits']) != 1:
            _fail('single_source_batch_required')
        return goal


class _Windows(_PrefixEvidence, direct.DirectDesktopSession):
    pass


def _sessions(state, binding, prompt, *, stop=lambda: False, backend=None, guard=None, prefix=None, historical=False):
    if historical and any(not (state / name / 'session.json').is_file() for name in ('office', 'windows')):
        _fail('receipts_missing')
    approval = binding['approval']
    selected = approval['office']
    kind = _Office
    if historical:
        candidate = office.records_io._load(state / 'office/session.json')[0].get('candidate')
        if type(candidate) is not str or re.fullmatch('[0-9a-f]{64}', candidate) is None:
            _fail('binding_changed')
        class History(kind):
            def _configuration(self):
                return {**super()._configuration(), 'candidate': candidate}
        kind = History
    office_binding = native_office.frozen_scope(selected, prompt)
    first = kind(state / 'office', selected['task'], selected['records'], selected['scope'],
        artifact_refs=selected['artifact_refs'], max_batches=selected['max_batches'], review_mode=True,
        review=(None if historical else lambda plan: native_office._wait_review(state, office_binding, plan, stop)),
        stop=stop, continuation_guard=guard)
    if historical:
        first.candidate = candidate
    scope = capability.desktop_scope(approval['windows'], prompt)
    second = _Windows(state / 'windows', prompt, scope['windows'], backend=backend,
                      scope=scope, stop=stop, continuation_guard=guard)
    if prefix is not None:
        for session in (first, second):
            head = session.root.relative_to(state).as_posix() + '/'
            session.prefix = {name[len(head):] for name in prefix if name.startswith(head)}
    return first, second


def _proof(state, binding, prompt, *, prefix=None, sessions=None):
    if prefix is not None:
        _check_prefix(state, prefix)
    first, second = sessions or _sessions(state, binding, prompt, prefix=prefix, historical=True)
    proofs, errors = {}, {}
    for name, session in (('office', first), ('windows', second)):
        try:
            proofs[name] = session.inspect()
        except Exception as exc:
            errors[name] = str(exc) if re.fullmatch('[a-z0-9_]{1,120}', str(exc)) else type(exc).__name__
    if errors:
        error = ComputerError('native_task_unified_executor_inspection_failed')
        error.executor_errors, error.executor_proofs = errors, proofs
        raise error
    office_proof, windows_proof = proofs['office'], proofs['windows']
    if office_proof['blocked_unknown'] or windows_proof['blocked']:
        _fail('unknown_no_replay')
    office_binding = native_office.frozen_scope(binding['approval']['office'], prompt)
    native_office.inspect_reviews(state, office_binding, first, paths=prefix)
    for session in (first, second):
        for _, request, reply in session._requests():
            result = reply['result'] if reply is not None else None
            if (not result or result.get('state') == 'unknown' or result.get('effects') == 'unknown'
                    or result.get('fatal') is True
                    or request['name'] in _MUTATIONS and result.get('state') not in {'verified', 'blocked'}):
                _fail('execution_not_verified')
    return {'blocked_unknown': False, 'office': office_proof, 'windows': windows_proof}


def _namespace(run_root):
    return 'u' + sha256(str(run_root).encode('utf-8')).hexdigest()[:24] + '_'


def _mapped_id(namespace, call_id):
    return namespace + sha256(call_id.encode('utf-8')).hexdigest()[:48]


class _Handler:
    def __init__(self, owner, names):
        self.owner, self.names = owner, names

    def tool_handler(self, payload):
        if type(payload) is not dict or payload.get('name') not in self.names:
            _fail('tool_scope_changed')
        return self.owner.tool_handler(payload)


class UnifiedSession:
    def __init__(self, run_root, task_root, binding, prompt, *, stop=lambda: False,
                 backend=None, verify=lambda: None, halted=None):
        self.run_root, self.task_root = safe_root(run_root), safe_root(task_root)
        self.state = safe_root(self.task_root / 'executor-state')
        _validate_binding(binding)
        if binding != frozen_scope(binding['approval'], prompt):
            _fail('binding_changed')
        if (self.run_root.name != 'run' or (not self.run_root.is_relative_to(self.task_root)
                and self.run_root.parent.parent != self.task_root.parent)):
            _fail('run_root_invalid')
        self.binding, self.prompt = deepcopy(binding), prompt
        self.stop, self.verify = stop, verify
        self.halted = halted if halted is not None else threading.Event()
        self.pause = threading.Event()
        self.lock = threading.RLock()
        self.closed = False
        self.namespace = _namespace(self.run_root)
        self.state.mkdir(exist_ok=True)
        lease = self.state / 'lease'
        if not lease.exists():
            with lease.open('xb') as stream:
                stream.write(b'!unified')
        self.lease = lease.open('r+b', buffering=0)
        try:
            _lock(self.lease)
        except BaseException:
            self.lease.close()
            raise
        try:
            saved = self.state / 'binding.json'
            if saved.exists():
                if _read(saved) != binding:
                    _fail('binding_changed')
                self._check_existing_state()
            else:
                if set(p.name for p in self.state.iterdir()) != {'lease'}:
                    _fail('state_not_exclusive')
                native_office.validate_office(binding['approval']['office'], binding['approval']['task'], live=True)
                write_new(saved, binding)
                write_new(self.state / 'office-binding.json', native_office.frozen_scope(binding['approval']['office'], prompt))
                (self.state / 'office-reviews').mkdir()
            self.office, self.windows = _sessions(self.state, binding, prompt, stop=stop, backend=backend)
            self.initial = _inventory(self.state)
            self.last_prefix = self.initial
            _proof(self.state, binding, prompt, sessions=(self.office, self.windows))
            self.guard = ContinuationGuard(self.namespace, {
                str(s.root): digest(s._configuration()) for s in (self.office, self.windows)},
                self._verify_dispatch, self.halted)
            self.office.continuation_guard = self.windows.continuation_guard = self.guard
            self.run_root.mkdir(parents=True, exist_ok=True)
            write_new(self.run_root / 'unified-binding.json', binding)
            write_new(self.run_root / 'unified-prefix.json', {
                'schema': 1, 'task_root': str(self.task_root), 'executor_root': str(self.state),
                'namespace': self.namespace, 'inventory': self.initial})
            (self.run_root / 'unified-calls').mkdir()
            self.office_handler = _Handler(self, {'office_observe', 'office_edit'})
            self.windows_handler = _Handler(self, {'desktop_observe', 'desktop_step'})
        except BaseException:
            self.close()
            raise

    def _check_existing_state(self):
        _proof(self.state, self.binding, self.prompt)

    def _verify_dispatch(self):
        if self.closed or self.halted.is_set():
            _fail('lease_required')
        if _read(self.state / 'binding.json') != self.binding:
            _fail('binding_changed')
        _check_prefix(self.state, self.last_prefix)
        self.verify()

    def request_pause(self):
        self.pause.set()

    def is_pause_requested(self):
        marker = self.run_root.parent / 'unified-pause-request.json'
        if marker.exists():
            from .dsh_native_gateway import encoded
            submission = _read(self.run_root.parent / 'submission.json')
            if _read(marker) != {'schema': 1, 'id': submission.get('id'),
                    'run_root': str(self.run_root),
                    'submission_sha256': sha256(encoded(submission)).hexdigest()}:
                _fail('pause_binding_changed')
            self.pause.set()
        return self.pause.is_set()

    def health(self):
        with self.lock:
            self._verify_dispatch()
            return _proof(self.state, self.binding, self.prompt, sessions=(self.office, self.windows))

    def tool_handler(self, payload):
        if (type(payload) is not dict or set(payload) not in (
                {'name', 'arguments', 'request_id'}, {'name', 'arguments', 'request_id', 'call_id'})
                or payload['name'] not in _TOOL_NAMES or type(payload['arguments']) is not dict
                or type(payload['request_id']) is not str
                or re.fullmatch('[A-Za-z0-9_-]{1,100}', payload['request_id']) is None):
            _fail('request_invalid')
        call = payload.get('call_id', payload['request_id'])
        if type(call) is not str or re.fullmatch('[A-Za-z0-9_-]{1,100}', call) is None:
            _fail('request_invalid')
        with self.lock, self.guard.activate():
            self._verify_dispatch()
            if (self.run_root / 'unified-seal.json').exists():
                _fail('run_sealed')
            request_id = _mapped_id(self.namespace, call)
            intent = {'schema': 1, 'namespace': self.namespace, 'request_id': request_id,
                      'outer_request_id': payload['request_id'], 'call_id': call,
                      'name': payload['name'], 'arguments': deepcopy(payload['arguments'])}
            folder = self.run_root / 'unified-calls'
            path = folder / (sha256(call.encode('utf-8')).hexdigest() + '.intent.json')
            reply_path = path.with_name(path.name.replace('.intent.', '.result.'))
            if path.exists():
                if _read(path) != intent:
                    _fail('request_id_reused')
                if not reply_path.exists():
                    self.halted.set()
                    _fail('unknown_no_replay')
                return deepcopy(_read(reply_path)['result'])
            # Both journals gate every next call, including observations in the other executor.
            self.health()
            _inspect_mappings(self.run_root, self.state, self.namespace)
            write_new(path, intent)
            dispatched = False
            try:
                if self.is_pause_requested() and payload['name'] in _MUTATIONS:
                    result = {'ok': False, 'state': 'blocked', 'effects': 'none',
                              'code': 'native_task_unified_boundary_pause', 'resumable': False}
                else:
                    session = self.office if payload['name'].startswith('office_') else self.windows
                    dispatched = True
                    result = session.tool_handler({'name': payload['name'], 'arguments': payload['arguments'],
                                                   'request_id': request_id, 'call_id': call})
                _check_prefix(self.state, self.last_prefix)
                write_new(reply_path, {'intent_sha256': digest(intent), 'dispatched': dispatched, 'result': result})
                self.last_prefix = _inventory(self.state)
            except BaseException:
                self.halted.set()
                raise
            if result.get('state') == 'unknown' or result.get('effects') == 'unknown' or result.get('fatal') is True:
                self.halted.set()
                _fail('unknown_no_replay')
            return result

    def inspect(self):
        self.health()
        proof = _proof(self.state, self.binding, self.prompt)
        return {**proof, 'calls': _inspect_mappings(self.run_root, self.state, self.namespace)}

    def seal(self):
        with self.lock:
            proof = self.inspect()
            value = {'schema': 1, 'binding_sha256': digest(self.binding),
                     'prefix': _inventory(self.state), 'proof': proof}
            path = self.run_root / 'unified-seal.json'
            if path.exists():
                if _read(path) != value:
                    _fail('seal_changed')
            else:
                write_new(path, value)
            return value

    def poll_reviews(self, review, stop=lambda: False):
        # Deliberately outside the tool lock: the handler waits with its native
        # Office lease held, while the UI only validates already prepared plans.
        return native_office.poll_reviews(self.state, review, lambda: self.stop() or stop())

    def close(self):
        if getattr(self, 'closed', True):
            return
        self.closed = True
        if not self.lease.closed:
            _unlock(self.lease)
            self.lease.close()


def new_session(run_root, task_root, binding, prompt, **kwargs):
    return UnifiedSession(run_root, task_root, binding, prompt, **kwargs)


def poll_reviews(run_root, review, stop=lambda: False):
    path = safe_root(run_root) / 'unified-prefix.json'
    if not path.exists():
        return 0
    start = _read(path)
    task_root = safe_root(start['task_root'])
    if start['executor_root'] != str(task_root / 'executor-state'):
        _fail('binding_changed')
    return native_office.poll_reviews(task_root / 'executor-state', review, stop)


def _inspect_mappings(run_root, state, namespace, *, prefix=None):
    by_request = {}
    for name in ('office', 'windows'):
        root = state / name
        for path in root.glob('requests/*.intent.json'):
            if prefix is not None and path.relative_to(state).as_posix() not in prefix:
                continue
            row = office.records_io._load(path)[0]
            if row['request_id'] in by_request:
                _fail('mapping_changed')
            by_request[row['request_id']] = (row, path)
    matched, calls = set(), []
    folder = run_root / 'unified-calls'
    stems = {p.name.removesuffix('.intent.json') for p in folder.glob('*.intent.json')}
    if any(p.name.removesuffix('.result.json') not in stems for p in folder.glob('*.result.json')):
        _fail('mapping_changed')
    for path in sorted(folder.glob('*.intent.json')):
        row, reply = _read(path), _read(path.with_name(path.name.replace('.intent.', '.result.')))
        if (set(row) != {'schema', 'namespace', 'request_id', 'outer_request_id', 'call_id', 'name', 'arguments'}
                or type(row['schema']) is not int or row['schema'] != 1 or row['namespace'] != namespace
                or type(row['call_id']) is not str or re.fullmatch('[A-Za-z0-9_-]{1,100}', row['call_id']) is None
                or row['request_id'] != _mapped_id(namespace, row['call_id'])
                or row['name'] not in _TOOL_NAMES or type(row['arguments']) is not dict
                or path.name != sha256(row['call_id'].encode('utf-8')).hexdigest() + '.intent.json'
                or set(reply) != {'intent_sha256', 'dispatched', 'result'}
                or reply['intent_sha256'] != digest(row) or type(reply['dispatched']) is not bool):
            _fail('mapping_changed')
        if reply['dispatched']:
            original, native_path = by_request.get(row['request_id'], (None, None))
            if (original is None or original['name'] != row['name'] or original['arguments'] != row['arguments']
                    or original['call_id'] != row['call_id'] or row['request_id'] in matched):
                _fail('mapping_changed')
            native_reply = office.records_io._load(native_path.with_name(native_path.name.replace('.intent.', '.result.')))[0]
            if native_reply['result'] != reply['result']:
                _fail('mapping_changed')
            matched.add(row['request_id'])
        elif (row['request_id'] in by_request or row['name'] not in _MUTATIONS
                or reply['result'] != {'ok': False, 'state': 'blocked', 'effects': 'none',
                                      'code': 'native_task_unified_boundary_pause', 'resumable': False}):
            _fail('mapping_changed')
        calls.append({'request': row, 'result': reply['result'], 'dispatched': reply['dispatched']})
    if {key for key in by_request if key.startswith(namespace)} != matched:
        _fail('mapping_unpaired')
    return calls


def inspect_unified(run_root, task_root=None, *, expected_scope=None, prompt=None):
    """Read only: validate both native journals at this run's explicit sealed prefix."""
    from .dsh_native_verification import uncached_dependency
    uncached_dependency()
    run_root = safe_root(run_root)
    binding = _validate_binding(_read(run_root / 'unified-binding.json'))
    start, seal = _read(run_root / 'unified-prefix.json'), _read(run_root / 'unified-seal.json')
    task_root = safe_root(task_root or start.get('task_root', ''))
    state = safe_root(task_root / 'executor-state')
    if (set(start) != {'schema', 'task_root', 'executor_root', 'namespace', 'inventory'}
            or start['schema'] != 1 or start['task_root'] != str(task_root) or start['executor_root'] != str(state)
            or start['namespace'] != _namespace(run_root) or run_root.name != 'run'
            or (not run_root.is_relative_to(task_root) and run_root.parent.parent != task_root.parent)
            or set(seal) != {'schema', 'binding_sha256', 'prefix', 'proof'} or seal['schema'] != 1
            or seal['binding_sha256'] != digest(binding) or _read(state / 'binding.json') != binding
            or expected_scope is not None and binding['approval'] != expected_scope):
        _fail('binding_changed')
    if prompt is None:
        prompt = office.records_io._load(state / 'windows/session.json')[0]['instruction']
    if binding != frozen_scope(binding['approval'], prompt):
        _fail('binding_changed')
    _check_prefix(state, start['inventory'])
    _check_prefix(state, seal['prefix'])
    if any(seal['prefix'].get(k) != v for k, v in start['inventory'].items()):
        _fail('prefix_changed')
    # Validate the latest complete task as well: later UNKNOWN cannot be hidden
    # behind an earlier clean prefix or be cleared by a read-only old-run view.
    _proof(state, binding, prompt)
    proof = _proof(state, binding, prompt, prefix=seal['prefix'])
    proof['calls'] = _inspect_mappings(run_root, state, start['namespace'], prefix=seal['prefix'])
    if proof != seal['proof']:
        _fail('seal_changed')
    return {**proof, 'requests': proof['calls'], 'prefix': seal['prefix'],
            'executor_root': str(state), 'binding': binding}
