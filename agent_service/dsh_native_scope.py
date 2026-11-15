"""Per-submission approval for the existing native browser and desktop guards.

Discovery is read-only. History validation never discovers or operates windows.
An approval is bound to the original task and is never inherited by a new task.
"""
from copy import deepcopy
from hashlib import sha256
import ipaddress
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

from .computer import digest
from .dsh_direct import DIRECT_STATES, DIRECT_TOOL_SPECS, DirectDesktopSession
from .dsh_desktop import _window_kind, validate_resource_access
from .dsh_gui_run import _windows, CLAIMS
from .dsh_trial import protected_resources
from .windows_access import AutoWindowsBackend
from . import windows_task


def _fail(code):
    raise ValueError('native_task_' + code)


def _sites(sites):
    if type(sites) is str:
        sites = sites.split()
    if type(sites) is not list or len(sites) > 8:
        _fail('browser_sites_invalid')
    urls, hosts = [], set()
    for site in sites:
        if type(site) is not str or not site or len(site) > 2048:
            _fail('browser_sites_invalid')
        url = site if '://' in site else 'https://' + site
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            if (parsed.scheme != 'https' or not host or parsed.username is not None
                    or parsed.password is not None or parsed.port is not None
                    or parsed.netloc != host or '\\' in url
                    or any(ord(c) <= 32 for c in url)):
                _fail('browser_sites_invalid')
            if (len(host) > 253 or '.' not in host or host.endswith(('.localhost', '.local', '.internal'))
                    or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', p)
                           for p in host.split('.'))):
                _fail('browser_sites_invalid')
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                _fail('browser_sites_invalid')
        except (ValueError, AttributeError):
            _fail('browser_sites_invalid')
        if url not in urls:
            urls.append(url)
        hosts.add(host)
    return urls, sorted(hosts)


def _file(path):
    path = Path(path).absolute()
    if (path.resolve() != path or not path.is_file()
            or any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction())
                   for p in (path, *path.parents))):
        _fail('browser_executable_invalid')
    return {'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest(), 'size': path.stat().st_size}


def _edge():
    for key in ('PROGRAMFILES(X86)', 'PROGRAMFILES', 'LOCALAPPDATA'):
        base = os.environ.get(key)
        if base:
            path = Path(base) / 'Microsoft/Edge/Application/msedge.exe'
            if path.is_file():
                return _file(path)
    _fail('browser_executable_missing')


def discover_windows(stop=lambda: False):
    blocked, _ = protected_resources(CLAIMS)
    return _windows(AutoWindowsBackend(), stop, blocked)


def _window_shape(windows):
    if (type(windows) is not list or len(windows) > 2
            or any(type(w) is not dict or _window_kind(w) is None
                   or not windows_task._IDENTITY <= set(w)
                   or any(type(w[k]) is not int or w[k] <= 0 for k in ('hwnd', 'pid'))
                   or any(not windows_task._text(w[k], 32768)
                          for k in windows_task._IDENTITY - {'hwnd', 'pid'}) for w in windows)
            or len({w['hwnd'] for w in windows}) != len(windows)):
        _fail('windows_scope_invalid')


def prepare_scope(task, sites='', windows=None, web_interaction=False):
    if type(task) is not str or not task.strip():
        _fail('scope_instruction_invalid')
    urls, hosts = _sites(sites)
    if type(web_interaction) is not bool:
        _fail('browser_interaction_invalid')
    windows = deepcopy(windows if windows is not None else [])
    _window_shape(windows)
    if web_interaction and (not hosts or windows):
        _fail('browser_interaction_requires_sites_only')
    blocked, sources = protected_resources(CLAIMS) if windows else ([], [])
    if windows:
        listed = _windows(AutoWindowsBackend(), lambda: False, blocked)
        if any(w not in listed for w in windows):
            _fail('window_changed')
    value = {'schema': 1, 'task': task.strip(), 'sites': urls, 'browser_hosts': hosts,
             'edge': _edge() if hosts else None, 'windows': windows,
             'states': sorted(DIRECT_STATES), 'blocked_resources': blocked,
             'resource_sources': sources}
    if web_interaction:
        from .dsh_native_web import interaction_config
        interaction_config(task.strip(), hosts, version=4)
        value.update(schema=2, web_interaction=True, web_policy_version=4)
    return {**value, 'sha256': digest(value)}


def validate_scope(scope, task, *, live=False, stop=lambda: False):
    required = {'schema', 'task', 'sites', 'browser_hosts', 'edge', 'windows', 'states',
                'blocked_resources', 'resource_sources', 'sha256'}
    web = type(scope) is dict and scope.get('schema') == 2
    extras = ({'web_interaction'} | ({'web_policy_version'} if 'web_policy_version' in scope else set())) if web else set()
    if (type(scope) is not dict or set(scope) != required | extras or type(scope['schema']) is not int
            or scope['schema'] not in (1, 2) or scope['task'] != task
            or scope['sha256'] != digest({k: v for k, v in scope.items() if k != 'sha256'})
            or scope['states'] != sorted(DIRECT_STATES)):
        _fail('scope_binding_changed')
    urls, hosts = _sites(scope['sites'])
    if urls != scope['sites'] or hosts != scope['browser_hosts']:
        _fail('scope_binding_changed')
    _window_shape(scope['windows'])
    if web:
        if scope['web_interaction'] is not True or not hosts or scope['windows']:
            _fail('browser_interaction_requires_sites_only')
        version = scope.get('web_policy_version', 1)
        if type(version) is not int or version not in (1, 2, 3, 4):
            _fail('browser_interaction_version_invalid')
        from .dsh_native_web import interaction_config
        interaction_config(task, hosts, version=version)
    validate_resource_access({'blocked_resources': scope['blocked_resources']}, scope['windows'])
    if type(scope['resource_sources']) is not list:
        _fail('scope_binding_changed')
    for source in scope['resource_sources']:
        if (type(source) is not dict or set(source) != {'file', 'sha256'}
                or sha256(Path(source['file']).read_bytes()).hexdigest() != source['sha256']):
            _fail('resource_evidence_changed')
    if hosts:
        edge = scope['edge']
        if (type(edge) is not dict or set(edge) != {'path', 'sha256', 'size'}
                or type(edge['path']) is not str or not Path(edge['path']).is_absolute()
                or Path(edge['path']).name.lower() != 'msedge.exe'
                or type(edge['sha256']) is not str or re.fullmatch(r'[a-f0-9]{64}', edge['sha256']) is None
                or type(edge['size']) is not int or edge['size'] < 0):
            _fail('browser_executable_invalid')
        if live and _file(edge['path']) != edge:
            _fail('browser_executable_changed')
    elif scope['edge'] is not None:
        _fail('scope_binding_changed')
    if live and scope['windows']:
        blocked, sources = protected_resources(CLAIMS)
        if blocked != scope['blocked_resources'] or sources != scope['resource_sources']:
            _fail('resource_evidence_changed')
        listed = _windows(AutoWindowsBackend(), stop, blocked)
        if any(w not in listed for w in scope['windows']):
            _fail('window_changed')
    return deepcopy(scope)


def desktop_scope(scope, prompt):
    if len(prompt) > 2000:
        _fail('windows_instruction_too_long')
    return {'schema': 1, 'instruction': prompt, 'windows': deepcopy(scope['windows']),
            'states': sorted(DIRECT_STATES), 'blocked_resources': deepcopy(scope['blocked_resources'])}


def frozen_web_scope(scope, prompt):
    validate_scope(scope, scope['task'])
    if scope.get('web_interaction') is not True:
        _fail('browser_interaction_not_enabled')
    return {'schema': 1, 'task': scope['task'], 'hosts': scope['browser_hosts'],
            'scope_sha256': scope['sha256'], 'prompt_sha256': digest(prompt)}


def launch_arguments(scope, windows_path):
    result = []
    for host in scope['browser_hosts']:
        result += ['--browser-host', host]
    if scope['edge']:
        result += ['--edge', scope['edge']['path']]
    if scope['windows']:
        result += ['--windows-scope', str(windows_path)]
    if scope.get('web_interaction'):
        result += ['--browser-interaction-scope', str(Path(windows_path).parent / 'web-scope.json')]
    return result


def inspect_permissions(root, scope, prompt, workspace):
    """Prove launch/profile permissions and native Windows receipts, without UI."""
    import json
    def read(name):
        return json.loads((Path(root) / name).read_text('utf-8-sig'))
    config, launch = read('profile-input.json'), read('launch.json')
    browser = {'enabled': bool(scope['browser_hosts']), 'headless': True}
    if scope['edge']:
        browser['executablePath'] = scope['edge']['path']
    required = {'profile', 'runtimeRoot', 'workspaceRoot', 'evidenceRoot', 'gatewayUrl', 'tokenEnv',
                'model', 'allowedBrowserHosts', 'windowsTools', 'readOnlyContinuation', 'rpcTimeoutMs', 'browser'}
    office_tools = config.get('officeTools', [])
    from .dsh_native_office import TOOLS as OFFICE_TOOLS
    web = scope.get('web_interaction') is True
    optional = {'officeTools'} | ({'browserInteraction'} if web else set())
    if (not required <= set(config) or set(config) - required - optional
            or office_tools not in ([], OFFICE_TOOLS)
            or office_tools and (scope['windows'] or scope['browser_hosts'])
            or config.get('profile') != 'headless'
            or config.get('runtimeRoot') != str(Path(__file__).resolve().parents[1] / 'data/dsh-native-182/runtime')
            or config.get('evidenceRoot') != str(Path(root) / 'tools')
            or config.get('tokenEnv') != 'JARVIS_DSH_LOCAL_TOKEN' or config.get('model') != 'gpt-6.1-terra'
            or config.get('rpcTimeoutMs') != (300000 if office_tools else 90000 if scope['windows'] else 30000)
            or config.get('workspaceRoot') != str(workspace)
            or config.get('allowedBrowserHosts') != scope['browser_hosts']
            or config.get('browser') != browser or config.get('readOnlyContinuation') is not False
            or config.get('windowsTools') != (DIRECT_TOOL_SPECS if scope['windows'] else [])
            or launch.get('task') != prompt or launch.get('workspace') != str(workspace)
            or launch.get('automatic_tasks') is not False or launch.get('continuation_source') is not None
            or launch.get('production_model') != 'existing CloudClient'):
        _fail('launch_scope_changed')
    if web:
        from .dsh_native_web import interaction_config
        if office_tools or config.get('browserInteraction') != interaction_config(scope['task'], scope['browser_hosts'], version=scope.get('web_policy_version', 1)):
            _fail('launch_scope_changed')
    command = launch.get('command', [])
    node = shutil.which('node')
    expected_command = [node, str(Path(config['runtimeRoot']) / 'node_modules/@deepseek-ai/dsh/lib/bin.js'),
        '--profile', 'headless', '--patch', str(Path(root) / 'patch.json'),
        '--json', '--permission-mode', 'workspace-write', '--approval-policy', 'never', '-']
    if not node or command != expected_command:
        _fail('launch_scope_changed')
    # Reuse the trusted generator's pure function to validate the *actual* patch,
    # including disabled tools, browser launch and all permission/boundary roots.
    # No provider, native executor, browser or session is started by this check.
    script = ("import{readFileSync}from'node:fs';"
        "import{makeProfilePatch}from'./integrations/dsh-native/profile.mjs';"
        "const c=JSON.parse(readFileSync(process.argv[1],'utf8'));"
        "const p=JSON.parse(readFileSync(process.argv[2],'utf8'));"
        "process.exit(JSON.stringify(makeProfilePatch(c))===JSON.stringify(p)?0:1)")
    env = {k: v for k, v in os.environ.items() if k.upper() in
           {'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'PROGRAMFILES', 'PROGRAMFILES(X86)'}}
    checked = subprocess.run([node, '--input-type=module', '-e', script,
        str(Path(root) / 'profile-input.json'), str(Path(root) / 'patch.json')],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if checked.returncode:
        _fail('profile_patch_changed')
    return inspect_desktop(root, config, prompt, expected_scope=desktop_scope(scope, prompt) if scope['windows'] else None)


def inspect_desktop(root, config, prompt=None, *, expected_scope=None):
    """Validate existing direct-session proof even for sources from the CLI."""
    import json
    session_path = Path(root) / 'windows/session.json'
    enabled = bool(config.get('windowsTools'))
    if not enabled:
        if session_path.exists():
            _fail('launch_scope_changed')
        return None
    if config['windowsTools'] != DIRECT_TOOL_SPECS:
        _fail('launch_scope_changed')
    # Constructor reopens only a pre-existing session: never manufacture proof.
    if not session_path.is_file():
        _fail('windows_receipts_missing')
    saved = windows_task._load(session_path)[0]
    expected = expected_scope or saved['scope']
    if prompt is None:
        prompt = json.loads((Path(root) / 'launch.json').read_text('utf-8-sig'))['task']
    if (expected.get('instruction') != prompt or not expected.get('states')
            or not set(expected['states']) <= DIRECT_STATES):
        _fail('launch_scope_changed')
    session = DirectDesktopSession(Path(root) / 'windows', prompt, expected['windows'], scope=expected)
    proof = session.inspect()
    if proof.get('blocked') or any(row.get('result') is None
            or row['result'].get('state') == 'unknown' or row['result'].get('effects') == 'unknown'
            for row in proof['requests']):
        _fail('windows_unknown_no_replay')
    # The direct inspector verifies every child seal, goal, native inventory and
    # summary. A successful outer RPC alone is never desktop execution proof.
    for row in proof['requests']:
        result = row['result']
        if row['request']['name'] == 'desktop_step' and (
                result.get('ok') is not True or result.get('state') != 'verified'
                or result.get('effects') != 'verified' or not result.get('execution_number')):
            if result.get('state') != 'blocked' or result.get('effects') != 'none':
                _fail('windows_execution_not_verified')
    return proof
