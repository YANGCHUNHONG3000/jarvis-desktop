"""Narrow parent desktop tools for the isolated DSH loop.

DSH chooses listed goals; existing Windows stages own discovery, policy,
approval, dispatch and native verification. No model or UI is invoked here
except through the supplied production backend. Reopened jobs are read-only.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import time

from .computer import ComputerError, digest, safe_root, same_identity
from .run_lifecycle import _lock, _unlock
from . import windows_intent as intent, windows_stages as stages
from . import windows_task as task, windows_visual_proposal as visual


STATES = frozenset({'selected', 'expanded', 'collapsed', 'focused', 'value',
                    'checked', 'information', 'next_hit', 'close_find'})
# Compact form of the existing windows_intent.SYSTEM/_goal value semantics.
# This is a schema hint, never permission to expand a listed candidate's scope.
VALUE_CONTRACT = (
    'Condition value is typed, never a description of the requested result. '
    'selected/expanded/focused require true; collapsed requires false; checked uses the desired boolean. '
    'information requires a boolean: word.statistics uses true and locally opens, captures actual values, '
    'and closes the original panel; excel.display_formulas uses the requested boolean. '
    'next_hit/close_find require true. information/next_hit/close_find require retain=false; '
    'focused also requires retain=false. Only state value uses a plain single-line Find text string '
    'of at most 300 characters, taken literally from the original instruction (or empty). '
    'Never put text such as "word count and pages" into information.value. '
    'Use only the listed candidate ID and its listed states; preserve unfinished work in remaining_instruction.'
)
TOOL_SPECS = [
    {'name': 'desktop_observe',
     'description': 'Observe the originally authorized windows and discover policy-supported candidate IDs. No action or model call.',
     'parameters': {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}},
    {'name': 'desktop_step',
     'description': 'Propose exactly one listed condition from the latest observation. Parent verifies a fresh observation, fixed authorization scope and original Windows stages before execution. Never repeat completed work. Unknown stops permanently. ' + VALUE_CONTRACT,
     'parameters': {'type': 'object', 'properties': {
         'observation_id': {'type': 'string'}, 'stage_instruction': {'type': 'string'},
         'remaining_instruction': {'type': 'string'},
         'conditions': {'type': 'array', 'items': {'type': 'object', 'properties': {
             'id': {'type': 'string'}, 'state': {'type': 'string', 'enum': sorted(STATES)},
             'value': {'description': 'Use the typed value required by the chosen state in the tool value contract; never descriptive prose.',
                       'oneOf': [{'type': 'string'}, {'type': 'boolean'}, {'type': 'integer'}]},
             'retain': {'type': 'boolean'}}, 'required': ['id', 'state', 'value', 'retain'],
             'additionalProperties': False}}},
         'required': ['observation_id', 'stage_instruction', 'remaining_instruction', 'conditions'],
         'additionalProperties': False}},
]


def _window_kind(window):
    if window.get('profile') == 'explorer' and window.get('class_name') == 'CabinetWClass':
        return 'explorer'
    name = window.get('image', '').replace('\\', '/').rsplit('/', 1)[-1].casefold()
    if (name == 'wps.exe' and window.get('class_name') in {'OpusApp', 'XLMAIN'}
            or name == 'et.exe' and window.get('class_name') == 'XLMAIN'):
        return 'wps'
    return None


def _blocked_resources(scope):
    resources = scope.get('blocked_resources', [])
    if (type(resources) is not list or len(resources) > 64
            or any(type(item) is not dict
                   or set(item) not in ({'owner_hwnd', 'owner_pid'}, {'owner_hwnd', 'owner_pid', 'owner_created'})
                   or type(item.get('owner_hwnd')) is not int or item['owner_hwnd'] <= 0
                   or type(item.get('owner_pid')) is not int or item['owner_pid'] <= 0
                   or ('owner_created' in item and not task._text(item['owner_created'], 100))
                   for item in resources)):
        raise ComputerError('dsh_desktop_scope_invalid')
    if len({digest(item) for item in resources}) != len(resources):
        raise ComputerError('dsh_desktop_scope_invalid')
    return resources


def validate_resource_access(scope, observed):
    """Reject a quarantined native owner, even under a different top window.

    Dialog processes can differ from the document process. PID/creation are
    evidence, never a release token: any protected owner HWND stays blocked,
    including missing identity and apparent HWND/PID reuse under a new top window.
    No native observation is performed by this pure evidence check.
    """
    resources = _blocked_resources(scope)
    if not resources:
        return observed
    handles = set()
    pending, visited, nodes = [(observed, 0)], set(), 0
    while pending:
        value, depth = pending.pop()
        if type(value) not in (dict, list, tuple) or id(value) in visited:
            continue
        visited.add(id(value))
        nodes += 1
        if depth > 32 or nodes > 50000:
            raise ComputerError('dsh_desktop_resource_evidence_invalid')
        if type(value) is dict:
            hwnd = value.get('hwnd')
            if type(hwnd) is int and hwnd > 0:
                handles.add(hwnd)
            owner = value.get('owner_hwnd')
            if type(owner) is int and owner > 0:
                handles.add(owner)
            runtime = value.get('runtime_id')
            if (type(runtime) in (list, tuple) and len(runtime) >= 2
                    and runtime[0] == 42 and type(runtime[1]) is int and runtime[1] > 0):
                handles.add(runtime[1])
            pending.extend((item, depth + 1) for item in value.values())
        else:
            pending.extend((item, depth + 1) for item in value)
    for protected in resources:
        hwnd = protected['owner_hwnd']
        if hwnd in handles:
            raise ComputerError('dsh_desktop_protected_resource')
    return observed


class _ResourceGuard:
    _observations = frozenset({'observe', 'observe_target', 'observe_condition',
                              'office_snapshot', 'visual_snapshot', 'visual_form_snapshot',
                              'reviewed_snapshot'})

    def __init__(self, backend, scope):
        self.backend, self.scope = backend, _json(scope)
        self.latest = {}

    @property
    def information_task_root(self):
        return self.backend.information_task_root

    @information_task_root.setter
    def information_task_root(self, root):
        # windows_task sets this one execution context attribute before the
        # bound Auto backend methods inspect prior information-phase evidence.
        self.backend.information_task_root = root

    def __getattr__(self, name):
        method = getattr(self.backend, name)
        if name not in self._observations or not callable(method):
            return method
        def observed(*args, **kwargs):
            result = method(*args, **kwargs)
            validate_resource_access(self.scope, result)
            window = result.get('window') if type(result) is dict else None
            if type(window) is dict and type(window.get('hwnd')) is int:
                self.latest[window['hwnd']] = deepcopy(result)
            return result
        return observed

    def candidates(self, observation, condition):
        validate_resource_access(self.scope, observation)
        self.latest[condition['window']['hwnd']] = deepcopy(observation)
        return self.backend.candidates(observation, condition)

    def act(self, window, control, action, value, before, operation, *, stop):
        # Recheck the exact native owner before delegating to the unchanged
        # production executor. The original task still owns its fresh reads.
        validate_resource_access(self.scope, {'observation': self.latest.get(window['hwnd'], {}),
                                              'window': window, 'control': control})
        return self.backend.act(window, control, action, value, before, operation, stop=stop)


def guard_backend(backend, scope):
    """Shared baseline/DSH wrapper; no UI call and no new execution authority."""
    _blocked_resources(scope)
    if isinstance(backend, _ResourceGuard):
        if backend.scope != scope:
            raise ComputerError('dsh_desktop_binding_changed')
        return backend
    return _ResourceGuard(backend, scope)


def validate_scope_goal(scope, goal):
    """Shared pre-dispatch scope guard for baseline and DSH stages.

    The parent session separately binds the original instruction. A stage's
    instruction is only its current part, so its text cannot grant authority.
    Native discovery and task validation remain authoritative for exact values.
    """
    from . import office_information as information, windows_winapp_office as office
    _blocked_resources(scope)
    goal = task.validate_goal(goal)
    validate_resource_access(scope, goal)
    for condition in goal['conditions']:
        if not any(same_identity(condition['window'], w) for w in scope['windows']):
            raise ComputerError('dsh_desktop_goal_outside_scope')
        selector = condition['selector']
        if information.is_goal(selector):
            _, proof = information.decode(selector, condition['value'])
            validate_resource_access(scope, proof)
            state = 'information'
        elif office.is_goal(selector):
            token, snapshot = office.decode(selector, condition['value'])
            validate_resource_access(scope, snapshot)
            state = token['source']['role']
        else:
            state = condition['state']
            if state == 'value' and (_window_kind(condition['window']) != 'wps'
                    or selector.get('type') != 'ComboBox' or selector.get('name') not in intent.access.FIND_FIELDS
                    or (condition['value'] and condition['value'] not in scope['instruction'])):
                raise ComputerError('dsh_desktop_goal_outside_scope')
            if state == 'checked':
                from .windows_controls import _FIND_CHECKBOXES
                if (_window_kind(condition['window']) != 'wps' or selector.get('type') != 'CheckBox'
                        or selector.get('name') not in _FIND_CHECKBOXES):
                    raise ComputerError('dsh_desktop_goal_outside_scope')
        if state not in scope['states'] or state not in STATES:
            raise ComputerError('dsh_desktop_goal_outside_scope')
    return goal


def _json(value):
    """Detach JSON evidence and make local Paths serializable, never repr()."""
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False,
                                default=lambda item: str(item) if isinstance(item, Path) else
                                (_ for _ in ()).throw(TypeError('not JSON'))))


def _code(exc):
    code = str(exc) if isinstance(exc, ComputerError) else ''
    return code if re.fullmatch(r'[a-z][a-z0-9_]{0,140}', code) else 'dsh_desktop_failed'


class CaptureReady(Exception):
    """Pure local escape before proposal creation, model calls or actions."""
    def __init__(self, context, fresh):
        self.context, self.fresh = context, fresh


class _Meter:
    def __init__(self, backend):
        self.backend = backend
        self.metrics = {'observes': 0, 'observe_seconds': 0.0, 'act_calls': 0}

    @property
    def information_task_root(self):
        return self.backend.information_task_root

    @information_task_root.setter
    def information_task_root(self, root):
        self.backend.information_task_root = root

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def observe(self, window, *, stop):
        self.metrics['observes'] += 1
        started = time.monotonic()
        try:
            result = self.backend.observe(window, stop=stop)
            if not same_identity(result.get('window', {}), window):
                raise ComputerError('windows_stages_window_changed')
            return result
        finally:
            self.metrics['observe_seconds'] += time.monotonic() - started

    def act(self, *args, **kwargs):
        self.metrics['act_calls'] += 1
        return self.backend.act(*args, **kwargs)


class DesktopSession:
    def __init__(self, root, instruction, windows, backend=None, stop=lambda: False, *, scope=None,
                 continuation_guard=None):
        from .dsh_continuation import check_guard
        check_guard(continuation_guard)
        self.continuation_guard = continuation_guard
        if (not stages._valid_text(instruction) or type(windows) not in (list, tuple)
                or not 1 <= len(windows) <= 2 or not callable(stop)
                or any(type(w) is not dict or _window_kind(w) is None for w in windows)):
            raise ComputerError('dsh_desktop_input_invalid')
        windows = _json(windows)
        if (type(scope) is not dict or set(scope) not in (
                {'schema', 'instruction', 'windows', 'states'},
                {'schema', 'instruction', 'windows', 'states', 'blocked_resources'})
                or type(scope['schema']) is not int or scope['schema'] != 1
                or scope['instruction'] != instruction or scope['windows'] != windows
                or type(scope['states']) is not list or not scope['states']
                or any(type(s) is not str or s not in STATES for s in scope['states'])
                or len(set(scope['states'])) != len(scope['states'])):
            raise ComputerError('dsh_desktop_scope_invalid')
        _blocked_resources(scope)
        self.root = safe_root(root)
        self.instruction, self.windows, self.scope = instruction, windows, _json(scope)
        self.stop = stop
        self.backend = backend
        self.reopened = (self.root / 'session.json').exists()
        config = self._configuration()
        if self.reopened:
            if task._load(self.root / 'session.json')[0] != config:
                raise ComputerError('dsh_desktop_binding_changed')
        else:
            if self.root.exists() and any(self.root.iterdir()):
                raise ComputerError('dsh_desktop_root_not_exclusive')
            self.root.mkdir(parents=True, exist_ok=True)
            task._save(self.root / 'session.json', config)
            (self.root / 'requests').mkdir()
            (self.root / 'packets').mkdir()
            with (self.root / 'lease').open('xb') as stream:
                stream.write(b'!desktop'); stream.flush()
                import os
                os.fsync(stream.fileno())

    def _configuration(self):
        return {'schema': 1, 'instruction': self.instruction,
                'windows': self.windows, 'scope': self.scope}

    @contextmanager
    def _own(self):
        with (self.root / 'lease').open('r+b', buffering=0) as stream:
            _lock(stream)
            try:
                if task._load(self.root / 'session.json')[0] != self._configuration():
                    raise ComputerError('dsh_desktop_binding_changed')
                yield
            finally:
                _unlock(stream)

    def _stage_root(self):
        path = self.root / 'stages.json'
        return Path(task._load(path)[0]['root']) if path.exists() else None

    def _evidence_paths(self, pattern):
        """Enumeration hook for an explicitly sealed historical prefix."""
        return self.root.glob(pattern)

    def _requests(self):
        result = []
        for path in sorted(self._evidence_paths('requests/*.intent.json')):
            row = task._load(path)[0]
            output = path.with_name(path.name.replace('.intent.json', '.result.json'))
            reply = task._load(output)[0] if output.exists() else None
            if reply is not None and reply.get('request_sha256') != digest(row):
                raise ComputerError('dsh_desktop_evidence_changed')
            result.append((path, row, reply))
        return result

    def _blocked(self, requests):
        if any(reply is None for _, _, reply in requests):
            return 'dsh_desktop_pending_unknown'
        for _, _, reply in requests:
            if (reply['result'].get('state') == 'unknown'
                    or reply['result'].get('effects') == 'unknown'):
                return 'dsh_desktop_unknown_no_replay'
        return None

    def _backend(self):
        if self.backend is None:
            from .windows_access import AutoWindowsBackend
            self.backend = AutoWindowsBackend(parent=self.root / 'backend')
        return _Meter(guard_backend(self.backend, self.scope))

    def tool_handler(self, payload):
        if (type(payload) is not dict or set(payload) not in (
                {'request_id', 'name', 'arguments'}, {'request_id', 'name', 'arguments', 'call_id'})
                or ('call_id' in payload and (type(payload['call_id']) is not str or len(payload['call_id']) > 100))):
            raise ComputerError('dsh_desktop_request_invalid')
        result = self.handle(payload['name'], payload['arguments'], payload['request_id'],
                             call_id=payload.get('call_id'))
        if result.get('state') == 'unknown' or result.get('effects') == 'unknown':
            raise ComputerError('dsh_desktop_unknown_no_replay')
        return result

    def desktop_observe(self, args, request_id):
        return self.handle('desktop_observe', args, request_id)

    def desktop_step(self, args, request_id):
        return self.handle('desktop_step', args, request_id)

    def handle(self, name, args, request_id, *, call_id=None):
        if (type(request_id) is not str or re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id) is None
                or name not in {'desktop_observe', 'desktop_step'} or type(args) is not dict):
            raise ComputerError('dsh_desktop_request_invalid')
        request = _json({'schema': 1, 'request_id': request_id, 'name': name,
                         'arguments': args, 'call_id': call_id})
        if len(json.dumps(request, ensure_ascii=False)) > 16000:
            raise ComputerError('dsh_desktop_request_limit')
        with self._own():
            requests = self._requests()
            for _, old, reply in requests:
                if old['request_id'] == request_id:
                    if old != request:
                        raise ComputerError('dsh_desktop_request_id_reused')
                    if reply is None:
                        return {'ok': False, 'state': 'unknown', 'code': 'dsh_desktop_pending_unknown', 'resumable': False}
                    return deepcopy(reply['result'])
            blocked = self._blocked(requests)
            if blocked:
                return {'ok': False, 'state': 'unknown', 'code': blocked, 'resumable': False}
            if self.reopened:
                if self.continuation_guard is None:
                    return {'ok': False, 'state': 'blocked', 'code': 'dsh_desktop_restart_read_only', 'effects': 'none'}
                self.continuation_guard(self, name, args, request_id)
            if len(requests) >= 32:
                raise ComputerError('dsh_desktop_call_limit')
            path = self.root / 'requests' / f'{len(requests)+1:04}.intent.json'
            task._save(path, request)
            started, dispatched = time.monotonic(), [False]
            meter = self._backend()
            try:
                if self.stop():
                    raise ComputerError('windows_intent_cancelled')
                result = self._observe(args, meter) if name == 'desktop_observe' else self._step(args, meter, dispatched)
            except Exception as exc:
                result = {'ok': False, 'state': 'unknown' if dispatched[0] else 'blocked',
                          'effects': 'unknown' if dispatched[0] else 'none', 'code': _code(exc),
                          'resumable': False}
                if isinstance(exc, ComputerError) and str(exc) == 'dsh_desktop_stale_observation':
                    result['reobserve_required'] = True
                if isinstance(exc, ComputerError) and str(exc) == 'dsh_desktop_condition_value_invalid':
                    result['schema_hint'] = VALUE_CONTRACT
            result['metrics'] = {**meter.metrics, 'elapsed_seconds': time.monotonic() - started,
                                 'model_calls': 0, 'human_interventions': 0}
            task._save(path.with_name(path.name.replace('.intent.json', '.result.json')),
                       {'schema': 1, 'request_sha256': digest(request), 'result': _json(result)})
            return _json(result)

    def _view(self):
        root = self._stage_root()
        return stages.load(root) if root else {'completed_stages': [], 'remaining_instruction': self.instruction,
                                               'stage_number': 0, 'summary': None}

    def _observe(self, args, meter):
        if args:
            raise ComputerError('dsh_desktop_observe_arguments_invalid')
        view = self._view()
        if view['summary'] and view['summary']['state'] != 'verified':
            raise ComputerError('dsh_desktop_stage_unsettled')
        def capture(instruction, fresh, client, *, stop, visual_options):
            policy = meter if getattr(meter, 'provider_binding', None) is not None else None
            context, _ = intent._context(instruction, fresh, visual_options, policy=policy)
            raise CaptureReady(context, fresh)
        try:
            visual.propose(view['remaining_instruction'], [{'window': w} for w in self.windows],
                           meter, None, stop=self.stop, intent_mapper=capture)
        except CaptureReady as captured:
            if self._stage_root() is None:
                stage_root = stages.create(self.instruction, captured.fresh, parent=self.root / 'stages',
                                           provider_binding=getattr(meter, 'provider_binding', None))
                task._save(self.root / 'stages.json', {'root': str(stage_root)})
            context = json.loads(captured.context)
            context.update(original_instruction=self.instruction,
                           completed_stages=[r['instruction'] for r in view['completed_stages']])
            wire = json.dumps(context, ensure_ascii=False, separators=(',', ':'))
            packet = {'schema': 1, 'context': context, 'context_wire': wire,
                      'completed_stages': view['completed_stages'],
                      'remaining_instruction': view['remaining_instruction'],
                      'sequence': len(list((self.root / 'packets').glob('*.json'))) + 1}
            packet['observation_id'] = digest(packet)
            task._save(self.root / 'packets' / f'{packet["sequence"]:04}.json', packet)
            return {'ok': True, 'state': 'observed', 'observation_id': packet['observation_id'],
                    'context': context, 'completed_stages': packet['completed_stages'],
                    'remaining_instruction': packet['remaining_instruction'], 'effects': 'none'}
        raise ComputerError('dsh_desktop_capture_not_completed')

    def _step_packet(self, args):
        if (set(args) != {'observation_id', 'stage_instruction', 'remaining_instruction', 'conditions'}
                or type(args['observation_id']) is not str
                or not stages._valid_text(args['stage_instruction'])
                or not stages._valid_text(args['remaining_instruction'], empty=True)
                or type(args['conditions']) is not list or len(args['conditions']) != 1):
            raise ComputerError('dsh_desktop_step_arguments_invalid')
        paths = sorted((self.root / 'packets').glob('*.json'))
        if not paths:
            raise ComputerError('dsh_desktop_observation_required')
        packet = task._load(paths[-1])[0]
        proof = {k: v for k, v in packet.items() if k != 'observation_id'}
        if digest(proof) != packet['observation_id'] or args['observation_id'] != packet['observation_id']:
            raise ComputerError('dsh_desktop_stale_observation')
        view = self._view()
        if (view['completed_stages'] != packet['completed_stages']
                or view['remaining_instruction'] != packet['remaining_instruction']):
            raise ComputerError('dsh_desktop_stale_observation')
        return packet

    def _validate_condition(self, item, packet):
        if (type(item) is not dict or set(item) != {'id', 'state', 'value', 'retain'}
                or type(item['id']) is not str or type(item['state']) is not str
                or item['state'] not in self.scope['states'] or type(item['retain']) is not bool):
            raise ComputerError('dsh_desktop_goal_outside_scope')
        rows = [(window, row) for window in packet['context']['windows'] for row in window['candidates']
                if row['id'] == item['id']]
        if len(rows) != 1 or item['state'] not in rows[0][1]['states']:
            raise ComputerError('dsh_desktop_goal_outside_scope')
        window, row = rows[0]
        state, value = item['state'], item['value']
        if (state == 'value' and (type(value) is not str or len(value) > 300
                                  or any(ord(c) < 32 for c in value))
                or state != 'value' and (type(value) is not bool
                    or state in {'selected', 'expanded', 'focused', 'next_hit', 'close_find'} and value is not True
                    or state == 'collapsed' and value is not False
                    or state == 'information' and row.get('capability_id') == 'word.statistics' and value is not True)):
            raise ComputerError('dsh_desktop_condition_value_invalid')
        if item['state'] == 'value' and (window['application'] != 'wps'
                or row['type'] != 'ComboBox'
                or not (row.get('future_find') or row['label'] in intent.access.FIND_FIELDS)
                or (item['value'] and item['value'] not in self.instruction)):
            raise ComputerError('dsh_desktop_goal_outside_scope')
        if item['state'] == 'checked':
            from .windows_controls import _FIND_CHECKBOXES
            if (window['application'] != 'wps' or row['type'] != 'CheckBox'
                    or row['label'] not in _FIND_CHECKBOXES):
                raise ComputerError('dsh_desktop_goal_outside_scope')
        return item

    def _step(self, args, meter, dispatched):
        packet = self._step_packet(args)
        self._validate_condition(args['conditions'][0], packet)
        response = {k: deepcopy(args[k]) for k in ('stage_instruction', 'remaining_instruction', 'conditions')}
        class ChosenClient:
            def complete(inner, system, user, *, max_tokens):
                if system != stages.SYSTEM or max_tokens != 1024 or user != packet['context_wire']:
                    raise ComputerError('dsh_desktop_stale_observation')
                return deepcopy(response)
        root = self._stage_root()
        preview = stages.advance(root, meter, ChosenClient(), stop=self.stop,
                                 task_base=self.root / 'tasks', proposal_base=self.root / 'proposals')
        # Full stage proof stays local. Approval derives solely from the fixed
        # parent scope, never the model's words or its tool declaration.
        if not preview.get('needs_acceptance'):
            raise ComputerError('dsh_desktop_stage_not_new')
        validate_scope_goal(self.scope, preview['goal'])
        task._save(self.root / 'requests' / f'preview-{preview["stage_number"]:02}.json', _json(preview))
        dispatched[0] = True
        result = stages.execute(root, meter, stop=self.stop)
        task._save(self.root / 'requests' / f'executed-{result["stage_number"]:02}.json', _json(result))
        summary = result.get('summary') or {}
        state = summary.get('state')
        protected_before_dispatch = False
        if (state != 'verified' and 'dsh_desktop_protected_resource' in {
                summary.get('code'), summary.get('cause_code')}):
            with task._own(result['task_root']):
                scan = task._scan(result['task_root'])
                protected_before_dispatch = scan['actions'] == 0 and not scan['uncertain']
        if protected_before_dispatch:
            return {'ok': False, 'state': 'blocked', 'effects': 'none',
                    'code': 'dsh_desktop_protected_resource', 'stage_number': result['stage_number'],
                    'automatic_goal_approvals': 1, 'resumable': False}
        return {'ok': state == 'verified', 'state': state if state in {'verified', 'failed'} else 'unknown',
                'effects': 'verified' if state == 'verified' else 'unknown',
                'code': summary.get('code', 'dsh_desktop_unverified'),
                'stage_number': result['stage_number'], 'completed_stages': result['completed_stages'],
                'remaining_instruction': result['remaining_instruction'],
                'task_completion': result.get('task_completion'),
                'required_information_verified': result.get('required_information_verified', False),
                'information_results': [{k: item.get(k) for k in ('capability_id', 'value', 'actual_saved', 'view_effect')}
                                        for item in result.get('information_results', [])],
                'automatic_goal_approvals': 1, 'resumable': False}

    def inspect(self):
        """Local read-only evidence view; does not observe the desktop or resume."""
        with self._own():
            requests = self._requests()
            view = self._view()
            totals = {'calls': len(requests), 'observes': 0, 'observe_seconds': 0.0,
                      'act_calls': 0, 'elapsed_seconds': 0.0, 'model_calls': 0,
                      'automatic_goal_approvals': 0, 'preauthorised_scopes': 1,
                      'human_interventions': 0, 'actions': 0}
            for _, _, reply in requests:
                if reply is None:
                    continue
                for key, value in reply['result'].get('metrics', {}).items():
                    totals[key] += value
                totals['automatic_goal_approvals'] += reply['result'].get('automatic_goal_approvals', 0)
            root = self._stage_root()
            if root:
                totals['automatic_goal_approvals'] = len(list(root.glob('approval-*.json')))
                for path in sorted(root.glob('stage-*.json')):
                    child = Path(task._load(path)[0]['task_root'])
                    with task._own(child):
                        totals['actions'] += task._scan(child)['actions']
            return _json({'schema': 1, 'root': self.root, 'scope': self.scope,
                          'reopened_read_only': self.reopened, 'blocked': self._blocked(requests),
                          'stage': view, 'metrics': totals,
                          'requests': [{'request': row, 'result': reply['result'] if reply else None}
                                       for _, row, reply in requests]})
