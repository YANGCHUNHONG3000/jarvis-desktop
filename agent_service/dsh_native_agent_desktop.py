"""Parent guard for the pinned upstream desktop MCP. No agent loop or API client.

Only read-only CLI observations run here; upstream MCP owns semantic dispatch.
Receipts are append-only and inspectors never start the executable or touch UIA.
"""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

from .computer import digest, write_new
from .dsh_native_verification import guard_file, verified_call


BASE = Path(__file__).resolve().parents[1]
BINARY = BASE / 'data/agent_desktop_runtime/v1.3.1-windows-x64/agent-desktop.exe'
BINARY_SHA = 'a7ef5e539fb97287a35eb9ed49d3803b4d6bd705bc4106eb28617229f9be679e'
# Capture of the fixed release's original 75-tool MCP schema, not a runtime
# dependency on a private validation/artifacts directory.
SCHEMA_SHA = '112c497e20b3ee45ad1395c352f9704442da718e74dfd3b24403000fb3b192d2'
PREFIX = 'mcp__agent-desktop__'
TOOLS = ('desktop_snapshot', 'desktop_get', 'desktop_is', 'desktop_set_value',
         'desktop_check', 'desktop_uncheck', 'desktop_expand', 'desktop_collapse', 'desktop_select')
READS = {'desktop_snapshot', 'desktop_get', 'desktop_is'}
REF = re.compile(r'@[A-Za-z0-9_-]+:e[1-9][0-9]*\Z')
CALL = re.compile(r'[A-Za-z0-9_.-]{1,160}\Z')
IDENTITY_KEYS = ('id', 'title', 'app_name', 'pid', 'process_instance')
PROFILE = 'owned-menu-v1'
CALCULATOR_PROFILE = 'calculator-controls-v1'

def scope_tools(scope):
    return (*TOOLS, 'desktop_click') if scope.get('schema') == 3 else TOOLS

def _calculator(window):
    from .dsh_native_calculator import is_calculator
    return is_calculator(window)

SENSITIVE = re.compile(r'password|passwd|credential|sign.?in|log.?in|密码|登录|凭据|验证码', re.I)


def _fail(reason):
    raise ValueError('native_agent_desktop_' + reason)


def _json(path):
    if Path(path).is_symlink():
        _fail('receipt_alias')
    guard_file(path)
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _physical(path):
    p = Path(path).absolute()
    for item in (p, *p.parents):
        if item.is_symlink() or (hasattr(item, 'is_junction') and item.is_junction()):
            _fail('path_alias')
    return p.resolve()


def _file(path):
    p = _physical(path)
    def read():
        data = p.read_bytes()
        return {'path': str(p), 'sha256': sha256(data).hexdigest(), 'size': len(data)}
    return verified_call('native.agent.file', str(p), read, files=(p,))


def runtime_identity():
    record = _file(BINARY)
    if record['path'] != str(BINARY.resolve()) or record['sha256'] != BINARY_SHA or record['size'] != 4037120:
        _fail('runtime_pin_changed')
    return record


def _schema():
    return SCHEMA_SHA


def _window(row):
    if type(row) is not dict:
        _fail('window_invalid')
    result = {key: row.get(key) for key in IDENTITY_KEYS}
    if (not re.fullmatch(r'w-[1-9][0-9]*', str(result['id']))
            or type(result['pid']) is not int or result['pid'] <= 0
            or any(type(result[k]) is not str or not result[k] for k in ('title', 'app_name', 'process_instance'))
            or SENSITIVE.search(result['title'])):
        _fail('window_invalid')
    app = result['app_name'].casefold().removesuffix('.exe')
    if app not in {'explorer', 'wps', 'et', 'wpp', 'calculatorapp', 'calculator', 'calc'}:
        _fail('window_app_denied')
    return result


def _same_window(approved, current, document_bound=False):
    keys = tuple(k for k in IDENTITY_KEYS if not document_bound or k != 'title')
    return all(approved.get(k) == current.get(k) for k in keys)


def _cli(args, home):
    identity = runtime_identity()
    env = os.environ.copy()
    env['AGENT_DESKTOP_HOME'] = str(_physical(home))
    process = subprocess.run([identity['path'], *args], env=env, capture_output=True,
                             timeout=25, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if len(process.stdout) > 8_000_000:
        _fail('observation_too_large')
    try:
        envelope = json.loads(process.stdout.decode('utf-8-sig'))
    except (UnicodeError, ValueError) as exc:
        raise ValueError('native_agent_desktop_observation_invalid') from exc
    if process.returncode != 0 or envelope.get('ok') is not True:
        _fail('observation_failed')
    return envelope


def discover_windows(home=None):
    result = _cli(['list-windows'], home or BASE / 'data/agent_desktop_discovery')
    rows = result.get('data')
    if isinstance(rows, dict):
        rows = rows.get('windows')
    if type(rows) is not list:
        _fail('window_list_invalid')
    accepted = []
    for row in rows:
        if row.get('minimized') is True or row.get('visible') is False:
            continue
        try:
            accepted.append(_window(row))
        except ValueError:
            continue
    return accepted


def _document_native(window, record, resource_window):
    from . import computer_uia as uia
    from .windows_file_dialog import document_status
    with uia._native():
        identity = uia._identity(int(window['id'][2:]))
        if (identity['pid'] != window['pid'] or identity['title'] != window['title']
                or any(identity.get(k) != resource_window.get(k)
                       for k in ('hwnd', 'pid', 'created', 'image', 'class_name'))):
            _fail('document_window_changed')
        status = document_status(identity, record['path'], lambda: uia._recheck(identity))
        if status.get('active') is not True or type(status.get('saved')) is not bool:
            _fail('document_not_bound')
    return status


def _document_live(window, record, resource_window):
    # The model gateway interpreter intentionally need not have Windows COM
    # installed. Reuse the established desktop environment for this read only
    # bounded worker; no UI/tree action operation exists in its protocol.
    from run_jarvis_desktop import desktop_python
    process = subprocess.run([desktop_python(), '-B', '-m', 'agent_service.dsh_native_agent_desktop',
                              '--document-status'], cwd=BASE,
                             input=json.dumps({'window': window, 'document': record,
                                               'resource_window': resource_window}).encode('utf-8'),
                             capture_output=True, timeout=22,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        value = json.loads(process.stdout.decode('utf-8'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('native_agent_desktop_document_worker_failed') from exc
    if process.returncode != 0 or value.get('ok') is not True:
        _fail('document_worker_failed')
    return value['status']


def _resource_windows(windows):
    from .windows_access import WindowsBackend
    rows = WindowsBackend().list_windows()
    result = []
    for window in windows:
        if _calculator(window):
            from .dsh_native_calculator import live_resource
            result.append(live_resource(window))
            continue
        matches = [row for row in rows if row.get('hwnd') == int(window['id'][2:])
                   and row.get('pid') == window['pid'] and row.get('title') == window['title']]
        if len(matches) != 1:
            _fail('resource_window_unbound')
        result.append(matches[0])
    return result


def _menu_proof(proof, window, resource):
    """Validate the *entire* upstream PID candidate pool, not its claimed owner.

    The pinned menu locator first probes every tool window of the PID, then
    Chromium roots of that PID. Its source_window_id is the requested root,
    not proof that the chosen popup belongs to that root. Requiring every
    top-level candidate to be structurally owned is intentionally conservative.
    """
    if (type(proof) is not dict or set(proof) != {'window', 'resource_window', 'candidates'}
            or proof['window'] != window or type(proof['resource_window']) is not dict
            or any(proof['resource_window'].get(k) != resource.get(k)
                   for k in ('hwnd', 'pid', 'created', 'image', 'class_name', 'profile'))
            or proof['resource_window'].get('title') != window['title']
            or type(proof['candidates']) is not list or not 1 <= len(proof['candidates']) <= 128):
        _fail('menu_owner_unproven')
    root = int(window['id'][2:])
    seen = set()
    for candidate in proof['candidates']:
        if (type(candidate) is not dict or set(candidate) != {'hwnd', 'pid', 'owners', 'tool'}
                or type(candidate['hwnd']) is not int or candidate['hwnd'] <= 0
                or candidate['pid'] != window['pid'] or type(candidate['tool']) is not bool
                or type(candidate['owners']) is not list or not 1 <= len(candidate['owners']) <= 17
                or candidate['owners'][0] != candidate['hwnd'] or candidate['owners'][-1] != root
                or any(type(h) is not int or h <= 0 for h in candidate['owners'])
                or len(set(candidate['owners'])) != len(candidate['owners'])
                or candidate['hwnd'] in seen):
            _fail('menu_owner_unproven')
        seen.add(candidate['hwnd'])
    if root not in seen:
        _fail('menu_owner_unproven')
    by_hwnd = {c['hwnd']: c for c in proof['candidates']}
    for candidate in proof['candidates']:
        for index, hwnd in enumerate(candidate['owners']):
            if hwnd not in by_hwnd or by_hwnd[hwnd]['owners'] != candidate['owners'][index:]:
                _fail('menu_owner_unproven')
    return proof


def _menu_native(window, resource):
    """Only Win32 census/ownership reads; never inspect unapproved UI content."""
    from . import computer_uia as uia
    import win32gui
    import win32process
    root = int(window['id'][2:])
    with uia._native():
        identity = uia._identity(root)
        candidates = []
        def visit(hwnd, _):
            if win32process.GetWindowThreadProcessId(hwnd)[1] != window['pid']:
                return
            owners = [hwnd]
            while owners[-1] != root:
                owner = win32gui.GetWindow(owners[-1], 4)  # GW_OWNER
                if (not owner or owner in owners or len(owners) >= 17
                        or win32process.GetWindowThreadProcessId(owner)[1] != window['pid']):
                    _fail('menu_owner_unproven')
                owners.append(owner)
            candidates.append({'hwnd': hwnd, 'pid': window['pid'], 'owners': owners,
                               'tool': bool(win32gui.GetWindowLong(hwnd, -20) & 0x80)})
            if len(candidates) > 128:
                _fail('menu_candidate_limit')
        win32gui.EnumWindows(visit, None)
        uia._recheck(identity)
        return _menu_proof({'window': window, 'resource_window': identity,
                            'candidates': candidates}, window, resource)


def _menu_live(window, resource):
    from run_jarvis_desktop import desktop_python
    process = subprocess.run([desktop_python(), '-B', '-m', 'agent_service.dsh_native_agent_desktop',
                              '--menu-owner-status'], cwd=BASE,
                             input=json.dumps({'window': window, 'resource_window': resource}).encode('utf-8'),
                             capture_output=True, timeout=22,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        value = json.loads(process.stdout.decode('utf-8'))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('native_agent_desktop_menu_worker_failed') from exc
    if process.returncode != 0 or value.get('ok') is not True:
        _fail('menu_owner_unproven')
    return _menu_proof(value.get('status'), window, resource)


def _capability_profile(observation_profile, execution_mode):
    if observation_profile is None and execution_mode is None:
        return None
    if observation_profile not in {PROFILE, CALCULATOR_PROFILE} or execution_mode not in {'foreground_allowed', 'background_required'}:
        _fail('capability_profile_invalid')
    # Select has a measured foreground side effect. No mutation in this pin
    # has a verified contract preserving foreground; semantic != background.
    return {'observation': observation_profile, 'execution_mode': execution_mode,
            'background_mutations_verified': False}


def prepare_scope(task, windows, document_paths=None, *, _resources=None,
                  observation_profile=None, execution_mode=None):
    profile = _capability_profile(observation_profile, execution_mode)
    if type(task) is not str or not task.strip() or len(task) > 20000:
        _fail('task_invalid')
    if type(windows) is not list or not 1 <= len(windows) <= 4:
        _fail('windows_invalid')
    approved = [_window(row) for row in windows]
    calculator = any(_calculator(w) for w in approved)
    if calculator and (len(approved) != 1 or observation_profile != CALCULATOR_PROFILE):
        _fail('calculator_scope_required')
    if not calculator and observation_profile == CALCULATOR_PROFILE:
        _fail('calculator_scope_required')
    if len({row['id'] for row in approved}) != len(approved):
        _fail('windows_duplicate')
    documents = {}
    for window_id, path in (document_paths or {}).items():
        window = next((w for w in approved if w['id'] == window_id), None)
        if window is None or _calculator(window) or window['app_name'].casefold().removesuffix('.exe') == 'explorer':
            _fail('document_window_invalid')
        record = _file(path)
        if Path(record['path']).suffix.casefold() not in {'.xlsx', '.docx'}:
            _fail('document_format_denied')
        documents[window_id] = record
    if any(not _calculator(w) and w['app_name'].casefold().removesuffix('.exe') != 'explorer' and w['id'] not in documents for w in approved):
        _fail('wps_document_required')
    resources = _resource_windows(approved) if _resources is None else deepcopy(_resources)
    if (type(resources) is not list or len(resources) != len(approved)
            or any((r.get('surface_hwnd') if _calculator(w) else r.get('hwnd')) != int(w['id'][2:]) or r.get('pid') != w['pid']
                   for r, w in zip(resources, approved))):
        _fail('resource_windows_invalid')
    result = {'schema': 1, 'task': task, 'binary': runtime_identity(), 'schema_sha256': _schema(),
              'windows': approved, 'resource_windows': resources, 'documents': documents, 'tools': list(TOOLS)}
    if profile is not None:
        result.update(schema=3 if calculator else 2, capability_profile=profile)
    result['tools'] = list(scope_tools(result))
    return result


def validate_scope(scope, task, live=False):
    if type(scope) is not dict or scope.get('task') != task:
        _fail('scope_task_changed')
    if type(scope.get('resource_windows')) is not list:
        _fail('resource_windows_invalid')
    _historical_scope(scope)
    expected = prepare_scope(task, scope.get('windows'),
                             {key: value['path'] for key, value in scope.get('documents', {}).items()},
                             _resources=scope.get('resource_windows'),
                             observation_profile=scope.get('capability_profile', {}).get('observation'),
                             execution_mode=scope.get('capability_profile', {}).get('execution_mode'))
    if expected != scope:
        _fail('scope_changed')
    if live:
        rows = discover_windows()
        for window in scope['windows']:
            document_bound = window['id'] in scope['documents']
            matches = [w for w in rows if _same_window(window, w, document_bound)]
            if len(matches) != 1:
                _fail('window_changed')
            if window['id'] in scope['documents']:
                resource = next(r for r in scope['resource_windows'] if r['hwnd'] == int(window['id'][2:]))
                _document_live(matches[0], scope['documents'][window['id']], resource)
    return deepcopy(scope)


def frozen_scope(scope, prompt):
    validate_scope(scope, scope.get('task'))
    if type(prompt) is not str or not prompt.strip():
        _fail('prompt_invalid')
    return {'schema': 1, 'prompt_sha256': digest(prompt), 'approval': deepcopy(scope)}


def _envelope(result):
    """Unwrap only established MCP/DSH wrappers, including serialized errors."""
    if type(result) is not dict:
        _fail('result_envelope_invalid')
    if type(result.get('ok')) is bool:
        return result
    if isinstance(result.get('value'), dict):
        return _envelope(result['value'])
    content = result.get('content')
    if type(content) is list:
        texts = [row.get('text') for row in content if isinstance(row, dict) and row.get('type') == 'text']
        if len(texts) == 1:
            try:
                return _envelope(json.loads(texts[0]))
            except (ValueError, TypeError):
                pass
    error = result.get('error')
    if isinstance(error, dict) and isinstance(error.get('message'), str):
        try:
            return _envelope(json.loads(error['message']))
        except ValueError:
            message = error['message']
            start = message.find('{')
            if start >= 0:
                try:
                    value, end = json.JSONDecoder().raw_decode(message[start:])
                    if not message[start + end:].strip():
                        return _envelope(value)
                except ValueError:
                    pass
    _fail('result_envelope_invalid')


def _ref_owner(ref, node, window, refmap, document_bound=False, surface='window'):
    _, local_ref = ref[1:].split(':')
    entry = refmap.get('inner', {}).get('@' + local_ref, {})
    if (entry.get('pid') != window['pid'] or entry.get('process_instance') != window['process_instance']
            or entry.get('source_app') != window['app_name']
            or entry.get('source_window_id') != window['id']
            or (not document_bound and entry.get('source_window_title') != window['title'])
            or type(entry.get('source_window_title')) is not str
            or entry.get('source_surface', 'window') != surface
            or any(entry.get(k) != node.get(k) for k in ('role', 'name', 'native_id'))):
        _fail('native_ref_owner_changed')


def _snapshot(envelope, window, refmap, document_bound=False, surface='window'):
    if envelope.get('ok') is not True or not isinstance(envelope.get('data'), dict):
        _fail('snapshot_failed')
    data = envelope['data']
    if (data.get('window') != {'id': window['id'], 'title': window['title']}
            or data.get('app') != window['app_name'] or type(data.get('tree')) is not dict
            or data.get('identity_unproven') is True):
        _fail('snapshot_owner_changed')
    nodes = {}
    def visit(node):
        if type(node) is not dict:
            _fail('snapshot_tree_invalid')
        ref = node.get('ref_id')
        if ref is not None:
            if type(ref) is not str or not REF.fullmatch(ref) or ref in nodes:
                _fail('snapshot_ref_invalid')
            snapshot_id, local_ref = ref[1:].split(':')
            if snapshot_id != data.get('snapshot_id'):
                _fail('snapshot_ref_wrong_snapshot')
            _ref_owner(ref, node, window, refmap, document_bound, surface)
            nodes[ref] = deepcopy(node)
        for child in node.get('children', []):
            visit(child)
    visit(data['tree'])
    return nodes


def _desired(name, args, state):
    states = state.get('states', [])
    if type(states) is not list:
        return False
    if name == 'desktop_set_value':
        return 'value' in state and state['value'] == args['value']
    if name == 'desktop_select':
        return 'selected' in states
    if name == 'desktop_check':
        return 'checked' in states
    if name == 'desktop_uncheck':
        return 'unchecked' in states
    if name == 'desktop_expand':
        return 'expanded' in states
    if name == 'desktop_collapse':
        return 'collapsed' in states
    return False


def _verified(name, args, envelope, supplemental=None, expected_role=None):
    if envelope.get('ok') is not True:
        return False
    data = envelope.get('data', {})
    if data.get('action') != name.removeprefix('desktop_').replace('_', '-'):
        return False
    if name == 'desktop_select' and supplemental is not None:
        return (data.get('disposition', {}).get('delivery') == 'delivered_verified'
                and data.get('action') == 'select'
                and data.get('steps') == [{'label': 'SelectionItemPattern.Select', 'outcome': 'succeeded',
                                          'mechanism': 'semantic_api', 'verified': True}]
                and supplemental.get('verification_scope') == 'element_state'
                and _desired(name, args, supplemental.get('post_state', {})))
    state = data.get('post_state', {})
    if expected_role is not None and state.get('role') != expected_role:
        return False
    desired = _post_satisfied(name, args, state)
    return (data.get('disposition', {}).get('delivery') == 'delivered_verified'
            and data.get('details', {}).get('verification_scope') ==
            ('element_value' if name == 'desktop_set_value' else 'element_state')
            and isinstance(state, dict) and desired)


def _post_satisfied(name, args, state):
    desired = _desired(name, args, state)
    # Upstream delivered_verified comes from a complete live state read. Its
    # negative state uses absence; a snapshot alone never receives this rule.
    if name == 'desktop_uncheck':
        states = state.get('states', [])  # upstream serde omits an empty Vec
        desired = isinstance(states, list) and not {'checked', 'indeterminate'} & set(states)
    if name == 'desktop_collapse':
        states = state.get('states', [])
        desired = isinstance(states, list) and 'expanded' not in states
    return desired


def _native_noop(name, args, envelope, expected_role):
    if name not in {'desktop_check', 'desktop_uncheck', 'desktop_expand', 'desktop_collapse'} or envelope.get('ok') is not True:
        return False
    data = envelope.get('data', {})
    state = data.get('post_state', {})
    return (data.get('action') == name.removeprefix('desktop_')
            and data.get('disposition', {}).get('delivery') == 'not_delivered'
            and data.get('steps') == [{'label': 'AlreadyInState', 'outcome': 'skipped',
                                      'mechanism': 'semantic_api', 'verified': True}]
            and data.get('details', {}).get('verification_scope') == 'element_state'
            and state.get('role') == expected_role and _post_satisfied(name, args, state))


class NativeAgentDesktopSession:
    def __init__(self, run_root, scope, task):
        self.run_root = _physical(run_root)
        self.root = self.run_root / 'agent-desktop'
        self.root.mkdir(parents=True, exist_ok=False)
        self.scope = validate_scope(scope, task)
        self.task = task
        self.config = {'schema': 1, 'binary': deepcopy(scope['binary']),
                       'home': str(self.run_root / 'home/agent-desktop'),
                       'windows': deepcopy(scope['windows']), 'task': task, 'tools': list(scope_tools(scope)),
                       'scope_sha256': digest(scope)}
        if scope['schema'] in {2, 3}:
            self.config.update(schema=scope['schema'], capability_profile=deepcopy(scope['capability_profile']))
        native_home = _physical(self.config['home'])
        if native_home.exists():
            _fail('fresh_home_required')
        # The pinned binary creates its own private Windows DACL. A Python
        # mkdir here inherits broader ACLs which upstream correctly rejects.
        native_home.parent.mkdir(parents=True, exist_ok=True)
        self.calculator_previous = None
        self.refs = {}
        self.pending = {}
        self.completed = set()
        self.none_streak = 0
        self.blocked = False
        self.lock = threading.Lock()
        write_new(self.root / 'scope.json', scope)
        write_new(self.root / 'config.json', self.config)

    def configuration(self):
        return deepcopy(self.config)

    def seed_completed(self, keys, calculator_previous=None):
        """Root supplies reconciled parent keys before any child observation."""
        if (type(keys) is not list or len(keys) != len(set(keys))
                or any(type(key) is not str or len(key) > 5000 for key in keys)
                or any(p.is_dir() for p in self.root.iterdir())):
            _fail('completion_seed_invalid')
        write_new(self.root / 'seed-completed.json', {'keys': keys})
        self.completed.update(keys)
        if self.scope['schema'] == 3:
            from .dsh_native_calculator import BUTTONS
            if calculator_previous is not None and calculator_previous not in BUTTONS:
                _fail('calculator_cursor_invalid')
            write_new(self.root / 'calculator-seed.json', {'previous': calculator_previous})
            self.calculator_previous = calculator_previous

    def _health(self):
        if self.blocked or (self.root / 'blocked.json').exists():
            _fail('unknown_locked')
        if (self.root / 'seal.json').exists():
            _fail('session_sealed')
        if self.pending:
            _fail('unfinished_call')
        validate_scope(self.scope, self.task)
        return {'ok': True, 'verified': True, 'unknown': False}

    def _guard_args(self, name, args):
        if name not in scope_tools(self.scope) or type(args) is not dict:
            _fail('tool_denied')
        profile = self.scope.get('capability_profile', {})
        if name not in READS and profile.get('execution_mode') == 'background_required':
            _fail('background_mutation_unverified')
        if name == 'desktop_snapshot':
            allowed = {'app', 'window_id', 'surface', 'max_depth', 'timeout_ms', 'root', 'compact',
                       'interactive_only', 'skeleton', 'include_bounds'}
            surface = args.get('surface', 'window')
            menu = surface == 'menu' and profile.get('observation') == PROFILE
            if set(args) - allowed or (surface != 'window' and not menu):
                _fail('snapshot_scope_denied')
            matches = [w for w in self.scope['windows'] if w['id'] == args.get('window_id')]
            if len(matches) != 1 or ('app' in args and args['app'] != matches[0]['app_name']):
                _fail('snapshot_scope_denied')
            window = matches[0]
            if 'root' in args and (menu or args['root'] not in self.refs
                                  or self.refs[args['root']]['window'] != window
                                  or self.refs[args['root']].get('surface', 'window') != surface):
                _fail('snapshot_root_denied')
            if 'max_depth' in args and (type(args['max_depth']) is not int or not 1 <= args['max_depth'] <= 15):
                _fail('snapshot_depth_denied')
            return window
        allowed = {'ref_id', 'property'} if name in READS else {'ref_id', 'timeout_ms'}
        if name in {'desktop_select', 'desktop_set_value'}:
            allowed |= {'value'}
        if set(args) - allowed or not isinstance(args.get('ref_id'), str) or args['ref_id'] not in self.refs:
            _fail('ref_not_observed')
        if name not in READS and self.refs[args['ref_id']].get('surface', 'window') != 'window':
            _fail('menu_readonly')
        if name in {'desktop_get', 'desktop_is'} and self.refs[args['ref_id']].get('surface', 'window') == 'menu':
            # This pin does not attest live-vs-cache for these properties.
            # A newly owned snapshot is the available fresh menu read.
            _fail('menu_live_read_unproven_use_snapshot')
        if name == 'desktop_get' and args.get('property', 'text') not in {'text', 'value', 'title', 'bounds', 'role', 'states'}:
            _fail('property_denied')
        if name == 'desktop_is' and args.get('property', 'visible') not in {'visible', 'enabled', 'checked', 'focused', 'expanded', 'selected'}:
            _fail('property_denied')
        if 'timeout_ms' in args and (type(args['timeout_ms']) is not int or not 100 <= args['timeout_ms'] <= 10000):
            _fail('timeout_denied')
        return self.refs[args['ref_id']]['window']

    def _surface(self, name, args):
        return (args.get('surface', 'window') if name == 'desktop_snapshot'
                else self.refs[args['ref_id']].get('surface', 'window'))

    def _observe_menu(self, window, current, folder, prefix=''):
        resource = next(r for r in self.scope['resource_windows'] if r['hwnd'] == int(window['id'][2:]))
        proof = _menu_proof(_menu_live(current, resource), current, resource)
        write_new(folder / (prefix + 'menu-owner.json'), proof)
        return proof

    def _fresh_node(self, ref, window, folder):
        folder.mkdir(parents=True, exist_ok=True)
        document_bound = window['id'] in self.scope['documents']
        current = self._observe_window(window, folder, 'fresh-') if document_bound else window
        envelope = _cli(['snapshot', '--app', window['app_name'], '--window-id', window['id'],
                         '--surface', 'window', '--root', ref, '--max-depth', '1'], self.config['home'])
        write_new(folder / 'fresh-snapshot.json', envelope)
        refmap = self._refmap(envelope)
        write_new(folder / 'fresh-refmap.json', refmap)
        nodes = _snapshot(envelope, current, refmap, document_bound)
        old = self.refs[ref]['node']
        # The old root is retained in the native map, while the returned tree
        # root receives a newly allocated ref. Bind that returned root to the
        # exact old target; the eventual MCP dispatch still uses the old ref.
        node = envelope['data']['tree']
        _ref_owner(ref, old, current, refmap, document_bound)
        if any(node.get(k) != old.get(k) for k in ('name', 'role', 'native_id')):
            _fail('ref_identity_changed')
        # Drill-down retains the target ref; descendants may receive fresh IDs.
        for key, value in nodes.items():
            self.refs[key] = {'window': deepcopy(window), 'node': value}
        self.refs[ref] = {'window': deepcopy(window), 'node': deepcopy(node)}
        return node

    def _observe_window(self, window, folder, prefix=''):
        live = discover_windows(self.config['home'])
        write_new(folder / (prefix + 'windows.json'), live)
        document_bound = window['id'] in self.scope['documents']
        matches = [w for w in live if _same_window(window, w, document_bound)]
        if len(matches) != 1:
            _fail('window_changed')
        current = matches[0]
        if _calculator(window):
            from .dsh_native_calculator import live_resource
            resource = self.scope['resource_windows'][0]
            proof = live_resource(current, resource)
            if proof != resource:
                _fail('calculator_window_changed')
            write_new(folder / (prefix + 'calculator.json'), proof)
        if document_bound:
            record = self.scope['documents'][window['id']]
            if _file(record['path']) != record:
                _fail('document_bytes_changed')
            resource = next(r for r in self.scope['resource_windows'] if r['hwnd'] == int(window['id'][2:]))
            status = _document_live(current, record, resource)
            if (status.get('active') is not True or type(status.get('saved')) is not bool
                    or type(status.get('read_only')) is not bool):
                _fail('document_not_bound')
            write_new(folder / (prefix + 'document.json'), {'initial_window': window, 'observed_window': current,
                      'document': record, 'resource_window': resource, 'status': status})
        return current

    def _calculator_capture(self, window, folder, prefix):
        from .dsh_native_calculator import state
        envelope = _cli(['snapshot', '--app', window['app_name'], '--window-id', window['id'],
                         '--surface', 'window', '--max-depth', '10'], self.config['home'])
        refmap = self._refmap(envelope)
        _snapshot(envelope, window, refmap)
        value = state(envelope)
        write_new(folder / (prefix + '-calculator-snapshot.json'), envelope)
        write_new(folder / (prefix + '-calculator-refmap.json'), refmap)
        return value

    def _refmap(self, envelope):
        snapshot_id = envelope.get('data', {}).get('snapshot_id')
        if not isinstance(snapshot_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', snapshot_id):
            _fail('snapshot_id_invalid')
        path = _physical(Path(self.config['home']) / 'snapshots' / snapshot_id / 'refmap.json')
        value = _json(path)
        if type(value) is not dict or type(value.get('inner')) is not dict:
            _fail('native_refmap_invalid')
        return value

    def _action_policy(self, name, args, node, window):
        if _calculator(window):
            from .dsh_native_calculator import button
            if name != 'desktop_click' or not button(node):
                _fail('calculator_action_denied')
            return
        if name == 'desktop_click':
            _fail('calculator_action_denied')
        actions = node.get('available_actions', [])
        required = {'desktop_select': 'Select', 'desktop_set_value': 'SetValue',
                    'desktop_check': 'Toggle', 'desktop_uncheck': 'Toggle',
                    'desktop_expand': 'Expand', 'desktop_collapse': 'Collapse'}[name]
        if required not in actions:
            _fail('native_pattern_missing')
        if name == 'desktop_select' and (not node.get('name') or args.get('value') != node['name']):
            _fail('container_select_denied')
        if name == 'desktop_set_value':
            text = args.get('value')
            role = node.get('role', '').casefold().replace('_', '')
            label = node.get('name', '')
            if (type(text) is not str or not text or len(text) > 300 or text not in self.task
                    or any(ord(c) < 32 for c in text) or SENSITIVE.search(label)
                    or role not in {'edit', 'combobox', 'textbox', 'text field', 'textfield'}
                    or {'secure', 'password'} & set(node.get('states', []))):
                _fail('input_denied')
            # WPS text writes stay behind existing Office qualification. This
            # first adapter only admits Explorer's explicitly named search box.
            if window['app_name'].casefold().removesuffix('.exe') != 'explorer' or not re.search(r'search|搜索', label, re.I):
                _fail('office_content_write_denied')

    def tool_call(self, payload):
        with self.lock:
            phase = payload.get('phase') if isinstance(payload, dict) else None
            if phase in {'model', 'final'}:
                try:
                    response = self._health()
                    if phase == 'model' and self.none_streak >= 3:
                        if not (self.root / 'safe-stop.json').exists():
                            write_new(self.root / 'safe-stop.json', {'none_streak': self.none_streak,
                                      'reason': 'no_semantic_progress'})
                        return {'ok': False, 'verified': False, 'unknown': False, 'safe_stop': True,
                                'error': 'native_agent_desktop_no_semantic_progress'}
                    if phase == 'final':
                        write_new(self.root / 'seal.json', {'manifest': _manifest(self.root),
                                  'completed_semantic_keys': sorted(self.completed)})
                    return response
                except ValueError as exc:
                    return {'ok': False, 'verified': False, 'unknown': self.blocked, 'error': str(exc)}
            if phase not in {'before', 'after'}:
                return {'ok': False, 'error': 'native_agent_desktop_phase_denied'}
            call_id, full_name, args = payload.get('call_id'), payload.get('name'), payload.get('arguments')
            if not isinstance(call_id, str) or not CALL.fullmatch(call_id):
                return {'ok': False, 'error': 'native_agent_desktop_call_id_denied'}
            if phase == 'after':
                return self._after(call_id, full_name, args, payload.get('result'))
            if (self.root / 'seal.json').exists():
                return {'ok': False, 'delivery': 'none', 'unknown': False,
                        'error': 'native_agent_desktop_session_sealed'}
            if (self.root / 'safe-stop.json').exists():
                return {'ok': False, 'delivery': 'none', 'unknown': False, 'safe_stop': True,
                        'error': 'native_agent_desktop_no_semantic_progress'}
            folder = self.root / call_id
            if folder.exists():
                return {'ok': False, 'error': 'native_agent_desktop_duplicate_call'}
            folder.mkdir()
            write_new(folder / 'before.json', payload)
            write_new(folder / 'order.json', {'order': len([p for p in self.root.iterdir() if p.is_dir()])})
            try:
                self._health()
                name = full_name.removeprefix(PREFIX) if isinstance(full_name, str) and full_name.startswith(PREFIX) else ''
                window = self._guard_args(name, args)
                current = self._observe_window(window, folder)
                if self._surface(name, args) == 'menu':
                    self._observe_menu(window, current, folder)
                request = {'name': full_name, 'arguments': deepcopy(args), 'call_id': call_id,
                           'window': deepcopy(window), 'observed_window': current}
                response = {'ok': True}
                if name not in READS:
                    node = self._fresh_node(args['ref_id'], window, folder)
                    self._action_policy(name, args, node, window)
                    semantic = _canonical([window, node.get('name'), node.get('role'), name, args.get('value')])
                    if semantic in self.completed:
                        _fail('completed_action_refused')
                    if name == 'desktop_click':
                        before = self._calculator_capture(window, folder, 'before')
                        from .dsh_native_calculator import expected, target_value
                        want, expr = expected(target_value(node), before, self.calculator_previous)
                        from .dsh_native_calculator import numeric, expression
                        if want == numeric(before['CalculatorResults']) and expr == expression(before['CalculatorExpression']):
                            _fail('calculator_effect_not_observable')
                        request['calculator_previous'] = self.calculator_previous
                        semantic = _canonical([window, node.get('native_id'), name, before, self.calculator_previous])
                        if semantic in self.completed:
                            _fail('completed_action_refused')
                        request['calculator_before'] = before
                    request['semantic'] = semantic
                    request['node'] = node
                    if _desired(name, args, node):
                        response['noop_result'] = {'ok': True, 'jarvis_noop': True,
                                                   'data': {'reason': 'fresh_snapshot_satisfied', 'ref_id': args['ref_id']}}
                write_new(folder / 'actual.json', request)
                write_new(folder / 'decision.json', response)
                self.pending[call_id] = request
                return response
            except Exception as exc:
                response = {'ok': False, 'delivery': 'none', 'unknown': False, 'error': str(exc)}
                self.none_streak += 1
                write_new(folder / 'decision.json', response)
                write_new(folder / 'progress.json', {'none_streak': self.none_streak})
                return response

    def _after(self, call_id, name, args, result):
        request = self.pending.get(call_id)
        if request is None:
            return {'ok': False, 'unknown': self.blocked, 'error': 'native_agent_desktop_after_unpaired'}
        folder = self.root / call_id
        verified = unknown = False
        try:
            if name != request['name'] or args != request['arguments']:
                _fail('after_request_changed')
            envelope = _envelope(result)
            short = name.removeprefix(PREFIX)
            document_bound = request['window']['id'] in self.scope['documents']
            current = self._observe_window(request['window'], folder, 'after-') if document_bound else request['window']
            surface = self._surface(short, args)
            if surface == 'menu':
                # Explorer also needs an after-window read: menus are transient
                # and the upstream source label alone cannot attest ownership.
                if not document_bound:
                    current = self._observe_window(request['window'], folder, 'after-')
                after_menu = self._observe_menu(request['window'], current, folder, 'after-')
                if after_menu != _json(folder / 'menu-owner.json'):
                    _fail('menu_owner_changed')
            decision = _json(folder / 'decision.json')
            if 'noop_result' in decision:
                verified = envelope == decision['noop_result']
                unknown = not verified
                if verified:
                    self.completed.add(request['semantic'])
            elif short == 'desktop_snapshot':
                if envelope.get('ok') is True:
                    refmap = self._refmap(envelope)
                    write_new(folder / 'refmap.json', refmap)
                    nodes = _snapshot(envelope, current, refmap, document_bound, surface)
                    for ref, node in nodes.items():
                        self.refs[ref] = {'window': request['window'], 'node': node}
                        if surface == 'menu':
                            self.refs[ref]['surface'] = surface
                    verified = True
            elif short in READS:
                verified = envelope.get('ok') is True
            elif short == 'desktop_click':
                native_noop = False
                self._observe_window(request['window'], folder, 'after-')
                post = self._calculator_capture(request['window'], folder, 'post')
                from .dsh_native_calculator import verified as verify_click
                verified = verify_click(envelope, request['calculator_before'], post, request['node']['native_id']['value'], request['calculator_previous'])
                disposition = envelope.get('error', {}).get('disposition', {}) if envelope.get('ok') is False else envelope.get('data', {}).get('disposition', {})
                unknown = not verified and disposition.get('delivery') != 'not_delivered'
                if verified:
                    self.completed.add(request['semantic'])
                    self.calculator_previous = request['node']['native_id']['value']
            else:
                supplement = None
                if (short == 'desktop_select' and envelope.get('ok') is True
                        and envelope.get('data', {}).get('disposition', {}).get('delivery') == 'delivered_verified'):
                    # Select's upstream adapter verifies its own delivery but
                    # does not publish post_state. Preserve that original result
                    # and independently capture a strictly owned live subtree.
                    node = self._fresh_node(args['ref_id'], request['window'], folder / 'post')
                    supplement = {'verification_scope': 'element_state', 'post_state': node}
                    write_new(folder / 'verification.json', supplement)
                verified = _verified(short, args, envelope, supplement, request['node'].get('role'))
                native_noop = _native_noop(short, args, envelope, request['node'].get('role'))
                verified = verified or native_noop
                disposition = envelope.get('error', {}).get('disposition', {}) if envelope.get('ok') is False else envelope.get('data', {}).get('disposition', {})
                unknown = not verified and disposition.get('delivery') != 'not_delivered'
                if verified:
                    self.completed.add(request['semantic'])
            receipt = {'ok': True, 'verified': verified, 'unknown': unknown}
            if short not in READS and 'noop_result' not in decision and native_noop:
                receipt['native_noop'] = True
        except Exception as exc:
            unknown = True
            receipt = {'ok': True, 'verified': False, 'unknown': True, 'error': str(exc)}
        write_new(folder / 'after.json', {'name': name, 'arguments': args, 'call_id': call_id, 'result': result})
        write_new(folder / 'receipt.json', receipt)
        if receipt['verified'] is True and name.removeprefix(PREFIX) not in READS:
            self.none_streak = 0
        elif receipt['verified'] is False and receipt['unknown'] is False:
            self.none_streak += 1
        write_new(folder / 'progress.json', {'none_streak': self.none_streak})
        self.pending.pop(call_id)
        if unknown:
            self.blocked = True
            write_new(self.root / 'blocked.json', {'call_id': call_id, 'reason': 'unknown_delivery'})
        return receipt


def new_session(run_root, scope, task):
    return NativeAgentDesktopSession(run_root, scope, task)


def _manifest(root):
    result = {}
    for path in sorted(root.rglob('*.json')):
        if path == root / 'seal.json':
            continue
        _physical(path)
        result[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
    return result


def _historical_observation(scope, window, folder, prefix=''):
    rows = _json(folder / (prefix + 'windows.json'))
    document_bound = window['id'] in scope['documents']
    matches = [_window(w) for w in rows if _same_window(window, w, document_bound)]
    if len(matches) != 1:
        _fail('historical_live_owner_changed')
    current = matches[0]
    if _calculator(window):
        if _json(folder / (prefix + 'calculator.json')) != scope['resource_windows'][0]:
            _fail('historical_calculator_changed')
    if document_bound:
        proof = _json(folder / (prefix + 'document.json'))
        resource = next(r for r in scope['resource_windows'] if r['hwnd'] == int(window['id'][2:]))
        status = proof.get('status', {})
        if (set(proof) != {'initial_window', 'observed_window', 'document', 'resource_window', 'status'}
                or proof.get('initial_window') != window or proof.get('observed_window') != current
                or proof.get('document') != scope['documents'][window['id']]
                or proof.get('resource_window') != resource or status.get('active') is not True
                or type(status.get('saved')) is not bool or type(status.get('read_only')) is not bool):
            _fail('historical_document_changed')
    return current


def _historical_scope(scope):
    fields = {'schema', 'task', 'binary', 'schema_sha256', 'windows', 'resource_windows', 'documents', 'tools'}
    if scope.get('schema') in {2, 3}:
        fields.add('capability_profile')
        profile = scope.get('capability_profile')
        if (type(profile) is not dict or profile != _capability_profile(
                profile.get('observation'), profile.get('execution_mode'))):
            _fail('historical_capability_changed')
    if (set(scope) != fields or type(scope.get('schema')) is not int or scope['schema'] not in {1, 2, 3}
            or scope.get('tools') != list(scope_tools(scope))
            or scope['binary'] != {'path': str(BINARY.resolve()), 'sha256': BINARY_SHA, 'size': 4037120}
            or type(scope.get('task')) is not str or not scope['task'].strip()
            or not isinstance(scope.get('schema_sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', scope['schema_sha256'])
            or type(scope.get('windows')) is not list or not 1 <= len(scope['windows']) <= 4
            or any(_window(w) != w for w in scope['windows'])
            or len({w['id'] for w in scope['windows']}) != len(scope['windows'])
            or type(scope['resource_windows']) is not list or len(scope['resource_windows']) != len(scope['windows'])
            or type(scope['documents']) is not dict):
        _fail('historical_scope_changed')
    calc = any(_calculator(w) for w in scope['windows'])
    if (scope['schema'] == 3) != calc or calc and (len(scope['windows']) != 1 or scope.get('capability_profile', {}).get('observation') != CALCULATOR_PROFILE):
        _fail('historical_calculator_scope_changed')
    for window, resource in zip(scope['windows'], scope['resource_windows']):
        if (type(resource) is not dict or not {'hwnd', 'pid', 'created', 'image', 'class_name', 'title', 'profile'} <= set(resource)
                or (resource.get('surface_hwnd') if _calculator(window) else resource['hwnd']) != int(window['id'][2:]) or resource['pid'] != window['pid']
                or resource['title'] != window['title']
                or any(type(resource[k]) is not str or not resource[k] for k in ('created', 'image', 'class_name', 'title', 'profile'))):
            _fail('historical_resource_changed')
        if _calculator(window):
            from .dsh_native_calculator import resource_shape
            if not resource_shape(window, resource):
                _fail('historical_calculator_resource_changed')
        document = scope['documents'].get(window['id'])
        if not _calculator(window) and window['app_name'].casefold().removesuffix('.exe') != 'explorer':
            if (type(document) is not dict or set(document) != {'path', 'sha256', 'size'}
                    or type(document['path']) is not str or not Path(document['path']).is_absolute()
                    or Path(document['path']).suffix.casefold() not in {'.docx', '.xlsx'}
                    or not re.fullmatch('[a-f0-9]{64}', document.get('sha256', ''))
                    or type(document['size']) is not int or document['size'] < 0):
                _fail('historical_document_scope_changed')
        elif document is not None:
            _fail('historical_document_scope_changed')
    if set(scope['documents']) != {w['id'] for w in scope['windows'] if not _calculator(w) and w['app_name'].casefold().removesuffix('.exe') != 'explorer'}:
        _fail('historical_document_scope_changed')


def _historical_calculator_capture(folder, prefix, window):
    from .dsh_native_calculator import state
    envelope = _json(folder / (prefix + '-calculator-snapshot.json'))
    _snapshot(envelope, window, _json(folder / (prefix + '-calculator-refmap.json')))
    return state(envelope)


def inspect_agent_desktop(run_root, expected_config=None, allow_unsealed=False):
    """Read-only reconciliation; any unmatched dispatch remains UNKNOWN."""
    root = _physical(run_root) / 'agent-desktop'
    scope, config = _json(root / 'scope.json'), _json(root / 'config.json')
    expected = {'schema': 1, 'binary': scope['binary'], 'home': str(_physical(run_root) / 'home/agent-desktop'),
                'windows': scope['windows'], 'task': scope['task'], 'tools': list(scope_tools(scope)), 'scope_sha256': digest(scope)}
    if scope.get('schema') in {2, 3}:
        expected.update(schema=scope['schema'], capability_profile=deepcopy(scope.get('capability_profile')))
    if config != expected or (expected_config is not None and config != expected_config):
        _fail('historical_config_changed')
    _historical_scope(scope)
    ids, none, requests = [], [], []
    metrics = {'calls': 0, 'actions': 0, 'verified_actions': 0, 'noops': 0, 'known_none': 0, 'unknown': 0,
               'proof_reads': 0, 'native_noops': 0, 'safe_stop': False, 'none_streak': 0}
    tools = _physical(run_root) / 'tools'
    folders = [p for p in root.iterdir() if p.is_dir()]
    orders = [_json(p / 'order.json')['order'] for p in folders]
    if sorted(orders) != list(range(1, len(folders) + 1)):
        _fail('historical_order_changed')
    seeds = _json(root / 'seed-completed.json')['keys'] if (root / 'seed-completed.json').exists() else []
    if type(seeds) is not list or any(type(key) is not str for key in seeds) or len(set(seeds)) != len(seeds):
        _fail('historical_completion_seed_invalid')
    observed, completed, streak = {}, set(seeds), 0
    calculator_previous = None
    if scope['schema'] == 3 and (root / 'calculator-seed.json').exists():
        from .dsh_native_calculator import BUTTONS
        seed = _json(root / 'calculator-seed.json')
        calculator_previous = seed.get('previous')
        if set(seed) != {'previous'} or calculator_previous is not None and calculator_previous not in BUTTONS:
            _fail('historical_calculator_seed_changed')
        continuation = _json(Path(run_root) / 'agent-desktop-continuation.json')
        if continuation.get('scope') != scope or continuation.get('calculator_previous') != calculator_previous or continuation.get('completed_semantic_keys') != seeds:
            _fail('historical_calculator_seed_changed')
    for folder in sorted(folders, key=lambda p: _json(p / 'order.json')['order']):
        _physical(folder)
        before, decision = _json(folder / 'before.json'), _json(folder / 'decision.json')
        call_id = folder.name
        if before.get('call_id') != call_id:
            _fail('historical_call_changed')
        if decision.get('ok') is False:
            if (folder / 'actual.json').exists() or (folder / 'after.json').exists():
                _fail('rejected_call_dispatched')
            if any(_json(p).get('call_id') == call_id for p in tools.glob('*.intent.json')):
                _fail('rejected_call_has_native_intent')
            none.append(call_id)
            metrics['known_none'] += 1
            streak += 1
            if _json(folder / 'progress.json') != {'none_streak': streak}:
                _fail('historical_progress_changed')
            continue
        actual, after, receipt = (_json(folder / key) for key in ('actual.json', 'after.json', 'receipt.json'))
        if (actual['name'] != before.get('name') or actual['arguments'] != before.get('arguments')
                or after.get('name') != actual['name'] or after.get('arguments') != actual['arguments']
                or actual.get('call_id') != call_id or after.get('call_id') != call_id):
            _fail('historical_request_changed')
        matches = []
        for path in tools.glob('*.intent.json'):
            intent = _json(path)
            if intent.get('call_id') == call_id:
                matches.append((path, intent))
        if len(matches) != 1:
            _fail('historical_native_intent_missing')
        path, intent = matches[0]
        result = _json(path.with_name(path.name.replace('.intent.', '.result.')))
        final = _json(path.with_name(path.name.replace('.intent.', '.final.')))
        envelope = _envelope(after['result'])
        same_results = result.get('result') == after['result'] and final.get('result') == after['result']
        if 'result' not in result:
            failure = after['result']
            # The official bridge throws isError envelopes. The plugin's
            # exception receipt preserves the exact original Error, whereas
            # DSH final wraps it. Reconcile the embedded native JSON without
            # inventing a successful result or dropping either raw receipt.
            same_results = (isinstance(failure, dict) and failure.get('exception') is True
                            and failure.get('isError') is True and envelope.get('ok') is False
                            and result.get('error') == failure.get('error')
                            and final.get('result', {}).get('isError') is True
                            and _envelope(final['result']) == envelope)
        if (intent.get('name') != actual['name'] or intent.get('arguments') != actual['arguments']
                or not same_results
                or result.get('unknown') != receipt.get('unknown') or final.get('unknown') != receipt.get('unknown')):
            _fail('historical_native_result_changed')
        short = actual['name'].removeprefix(PREFIX)
        if receipt.get('unknown') is not False:
            _fail('historical_unverified')
        if short not in scope_tools(scope) or actual['window'] not in scope['windows']:
            _fail('historical_scope_changed')
        current = _historical_observation(scope, actual['window'], folder)
        if actual.get('observed_window') != current:
            _fail('historical_live_owner_changed')
        document_bound = actual['window']['id'] in scope['documents']
        after_current = _historical_observation(scope, actual['window'], folder, 'after-') if document_bound else actual['window']
        guard = object.__new__(NativeAgentDesktopSession)
        guard.scope, guard.task, guard.refs = scope, scope['task'], observed
        if guard._guard_args(short, actual['arguments']) != actual['window']:
            _fail('historical_arguments_changed')
        surface = guard._surface(short, actual['arguments'])
        if surface == 'menu':
            if not document_bound:
                after_current = _historical_observation(scope, actual['window'], folder, 'after-')
            resource = next(r for r in scope['resource_windows'] if r['hwnd'] == int(actual['window']['id'][2:]))
            menu = _menu_proof(_json(folder / 'menu-owner.json'), current, resource)
            after_menu = _menu_proof(_json(folder / 'after-menu-owner.json'), after_current, resource)
            if menu != after_menu:
                _fail('historical_menu_owner_changed')
        if short not in READS:
            fresh = _json(folder / 'fresh-snapshot.json')
            fresh_window = _historical_observation(scope, actual['window'], folder, 'fresh-') if document_bound else actual['window']
            fresh_refmap = _json(folder / 'fresh-refmap.json')
            nodes = _snapshot(fresh, fresh_window, fresh_refmap, document_bound)
            ref = actual['arguments']['ref_id']
            node = fresh['data']['tree']
            old = observed[ref]['node']
            _ref_owner(ref, old, fresh_window, fresh_refmap, document_bound)
            if any(node.get(k) != old.get(k) for k in ('name', 'role', 'native_id')) or actual.get('node') != node:
                _fail('historical_fresh_target_changed')
            guard._action_policy(short, actual['arguments'], node, actual['window'])
            semantic = _canonical([actual['window'], node.get('name'), node.get('role'), short,
                                   actual['arguments'].get('value')])
            if short == 'desktop_click':
                pre = _historical_calculator_capture(folder, 'before', actual['window'])
                if pre != actual.get('calculator_before'):
                    _fail('historical_calculator_pre_changed')
                if actual.get('calculator_previous') != calculator_previous:
                    _fail('historical_calculator_cursor_changed')
                from .dsh_native_calculator import expected
                expected(node['native_id']['value'], pre, calculator_previous)
                semantic = _canonical([actual['window'], node.get('native_id'), short, pre, calculator_previous])
            if actual.get('semantic') != semantic or semantic in completed:
                _fail('historical_action_repeated')
            for ref_id, value in nodes.items():
                observed[ref_id] = {'window': actual['window'], 'node': value}
            observed[ref] = {'window': actual['window'], 'node': deepcopy(node)}
            metrics['proof_reads'] += 1
        safe_none = (receipt.get('verified') is False and envelope.get('ok') is False
                     and (short in READS or envelope.get('error', {}).get('disposition', {}).get('delivery') == 'not_delivered'))
        if safe_none:
            none.append(call_id)
            metrics['known_none'] += 1
            streak += 1
        elif receipt.get('verified') is not True:
            _fail('historical_unverified')
        elif 'noop_result' in decision:
            if (short in READS or envelope != decision['noop_result'] or envelope.get('jarvis_noop') is not True
                    or not _desired(short, actual['arguments'], node)):
                _fail('historical_noop_changed')
            metrics['noops'] += 1
            completed.add(semantic)
            streak = 0
        elif short not in READS and receipt.get('native_noop') is True:
            if not _native_noop(short, actual['arguments'], envelope, node.get('role')):
                _fail('historical_native_noop_changed')
            metrics['native_noops'] += 1
            completed.add(semantic)
            streak = 0
        elif short == 'desktop_click':
            _historical_observation(scope, actual['window'], folder, 'after-')
            post = _historical_calculator_capture(folder, 'post', actual['window'])
            from .dsh_native_calculator import verified as verify_click
            if not verify_click(envelope, actual['calculator_before'], post, node['native_id']['value'], calculator_previous):
                _fail('historical_calculator_verification_changed')
            calculator_previous = node['native_id']['value']
            metrics['actions'] += 1
            metrics['verified_actions'] += 1
            completed.add(semantic)
            streak = 0
        elif short not in READS:
            supplement = None
            if short == 'desktop_select':
                post = _json(folder / 'post/fresh-snapshot.json')
                post_window = _historical_observation(scope, actual['window'], folder / 'post', 'fresh-') if document_bound else actual['window']
                post_refmap = _json(folder / 'post/fresh-refmap.json')
                _snapshot(post, post_window, post_refmap, document_bound)
                _ref_owner(actual['arguments']['ref_id'], node, post_window, post_refmap, document_bound)
                postnode = post['data']['tree']
                if any(postnode.get(k) != node.get(k) for k in ('name', 'role', 'native_id')):
                    _fail('historical_post_target_changed')
                supplement = _json(folder / 'verification.json')
                if supplement != {'verification_scope': 'element_state', 'post_state': postnode}:
                    _fail('historical_supplement_changed')
                metrics['proof_reads'] += 1
            if not _verified(short, actual['arguments'], envelope, supplement, node.get('role')):
                _fail('historical_verification_changed')
            metrics['actions'] += 1
            metrics['verified_actions'] += 1
            completed.add(semantic)
            streak = 0
        elif short == 'desktop_snapshot':
            nodes = _snapshot(envelope, after_current, _json(folder / 'refmap.json'), document_bound, surface)
            for ref_id, value in nodes.items():
                observed[ref_id] = {'window': actual['window'], 'node': value}
                if surface == 'menu':
                    observed[ref_id]['surface'] = surface
        elif envelope.get('ok') is not True:
            _fail('historical_read_failed')
        ids.append(call_id)
        requests.append({'request': before, 'result': after['result'], 'receipt': receipt})
        metrics['calls'] += 1
        if _json(folder / 'progress.json') != {'none_streak': streak}:
            _fail('historical_progress_changed')
    if (root / 'blocked.json').exists():
        _fail('historical_unknown_locked')
    seal = root / 'seal.json'
    if seal.exists():
        if _json(seal) != {'manifest': _manifest(root), 'completed_semantic_keys': sorted(completed)}:
            _fail('historical_seal_changed')
    elif not allow_unsealed:
        _fail('historical_task_unsealed')
    if (root / 'safe-stop.json').exists():
        if streak < 3 or _json(root / 'safe-stop.json') != {'none_streak': streak, 'reason': 'no_semantic_progress'}:
            _fail('historical_safe_stop_changed')
        metrics['safe_stop'] = True
    metrics['none_streak'] = streak
    return {'ok': True, 'tool_call_ids': ids, 'known_none_call_ids': none,
            'known_none_ids': none, 'metrics': metrics, 'requests': requests, 'scope': scope,
            'completed_semantic_keys': sorted(completed), 'seed_completed_keys': seeds,
            **({'calculator_previous': calculator_previous} if scope['schema'] == 3 else {})}


def _main():
    if sys.argv[1:] not in (['--document-status'], ['--menu-owner-status']):
        return 2
    try:
        request = json.loads(sys.stdin.buffer.read(64001).decode('utf-8'))
        menu = sys.argv[1:] == ['--menu-owner-status']
        fields = {'window', 'resource_window'} if menu else {'window', 'document', 'resource_window'}
        if set(request) != fields:
            _fail('worker_request_invalid')
        status = (_menu_native(request['window'], request['resource_window']) if menu else
                  _document_native(request['window'], request['document'], request['resource_window']))
        print(json.dumps({'ok': True, 'status': status}, ensure_ascii=True))
        return 0
    except Exception:
        error = ('native_agent_desktop_menu_owner_status_failed' if sys.argv[1:] == ['--menu-owner-status']
                 else 'native_agent_desktop_document_status_failed')
        print(json.dumps({'ok': False, 'error': error}))
        return 1


if __name__ == '__main__':
    raise SystemExit(_main())
