"""Pinned, supervised Windows-MCP transport; native policy stays authoritative."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import time

from .computer import ComputerError, safe_root, write_new, digest
from .process import WindowsJob

ROOT = Path(__file__).resolve().parents[1]
COMMIT = 'b69ec872623b403f647fb3777685d4cf2678d3a2'
RUNTIME = ROOT / 'data/tool_runtime/windows-mcp/b69ec872'
PYTHON = RUNTIME / 'venv/Scripts/python.exe'
# Filled from the isolated, inspected installation; never trust a mutable manifest alone.
SOURCE_SHA256 = '9e851a15a4c98a873f54444b0886b25f1758884d187d344fd8b960ce99171893'
ROUTES = {'toggle': 'windows-mcp-guarded-click-v1',
          'select': 'windows-mcp-guarded-click-v1'}
PROVIDER_BINDING = {'provider': 'windows-mcp', 'version': '0.8.8', 'commit': COMMIT,
                    'routes': ROUTES}
TOOLS = ('Click', 'ControlStatus', 'Snapshot', 'WaitFor')  # Upstream always retains read-only ControlStatus.
LIMIT = 250_000
ACTION_TRANSPORT_SECONDS = 12
NATIVE_READBACK_SECONDS = 12
COMPLETION_SECONDS = ACTION_TRANSPORT_SECONDS + NATIVE_READBACK_SECONDS


def is_action_request(request):
    return request.get('op') == 'act' and request.get('provider') == PROVIDER_BINDING


def supervisor_seconds(request, prepare_seconds):
    return prepare_seconds + COMPLETION_SECONDS if is_action_request(request) else prepare_seconds


class ActionBudget:
    """One bounded preparation phase followed by one completion window."""
    def __init__(self, root, prepare_seconds):
        if (type(prepare_seconds) not in (int, float) or not 0 < prepare_seconds <= 30):
            raise ComputerError('windows_mcp_timeout_invalid')
        self.root = safe_root(root)
        self.started = time.monotonic()
        self.prepare_seconds = prepare_seconds
        self.deadline = self.started + prepare_seconds
        self.absolute_deadline = self.deadline + COMPLETION_SECONDS
        self.completion_started = False

    def begin_effect(self):
        now = time.monotonic()
        if self.completion_started or now >= self.deadline:
            raise ComputerError('windows_cancelled_or_timeout')
        # Never renew this window, and never move the absolute operation bound.
        self.deadline = min(now + COMPLETION_SECONDS, self.absolute_deadline)
        self.completion_started = True
        write_new(self.root / 'mcp-phase-budget.json', {
            'schema': 1, 'phase': 'completion', 'at': time.time(),
            'prepare_seconds': self.prepare_seconds, 'prepare_elapsed_seconds': now - self.started,
            'completion_seconds': COMPLETION_SECONDS,
            'completion_policy': 'combined_action_and_native_readback',
            'action_transport_seconds': ACTION_TRANSPORT_SECONDS,
            'native_readback_allowance_seconds': NATIVE_READBACK_SECONDS,
            'total_limit_seconds': self.prepare_seconds + COMPLETION_SECONDS,
            'deadline_monotonic': self.deadline, 'absolute_deadline_monotonic': self.absolute_deadline})


def verify_runtime():
    package = safe_root(RUNTIME / 'venv/Lib/site-packages/windows_mcp')
    files = sorted(package.rglob('*.py')) if package.is_dir() else []
    rows = {p.relative_to(package).as_posix(): sha256(p.read_bytes()).hexdigest() for p in files}
    if (not PYTHON.is_file() or not rows or
            sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest() != SOURCE_SHA256):
        raise ComputerError('windows_mcp_runtime_mismatch')
    return PYTHON


def environment(root, *, max_tree_elements=500):
    if type(max_tree_elements) is not int or max_tree_elements not in (500, 1000):
        raise ComputerError('windows_mcp_snapshot_policy_invalid')
    # Deliberately do not forward API keys, provider configuration, Python paths or MCP flags.
    names = {'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP', 'PATH', 'PATHEXT',
             'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)'}
    env = {key: value for key, value in os.environ.items() if key.upper() in names}
    env.update(USERPROFILE=str(root), HOME=str(root), PYTHONUTF8='1', PYTHONIOENCODING='utf-8',
               PYTHONDONTWRITEBYTECODE='1', ANONYMIZED_TELEMETRY='false', POSTHOG_API_KEY='',
               WINDOWS_MCP_CONTROL='false', WINDOWS_MCP_WATCHDOG='false',
               WINDOWS_MCP_DISABLE_FLASH='1', WINDOWS_MCP_MAX_TREE_ELEMENTS=str(max_tree_elements),
               WINDOWS_MCP_UIA_CONNECTION_TIMEOUT_MS='1000', WINDOWS_MCP_UIA_TRANSACTION_TIMEOUT_MS='2000')
    return env


def snapshot_policy(hwnd, control, check=lambda: None):
    """Scope reads to the native-bound window, retaining legacy Find policy."""
    default = {'schema': 1, 'max_tree_elements': 500, 'owner_window': None, 'dialog_window': None}
    from . import windows_access as access, windows_controls as controls
    if (type(control) is dict and 'owner_hwnd' not in control
            and control.get('type') in {'CheckBox', 'RadioButton', 'TabItem'}):
        check()
        policy = {'schema': 3, 'max_tree_elements': 500, 'tree_scope': 'native_window_hwnd_v1',
                  'window': access.uia._identity(hwnd)}
        verify_snapshot_policy(policy, hwnd, control)
        return policy
    if (type(control) is not dict or control.get('owner_hwnd') != hwnd
            or control.get('name') not in controls._FIND_CHECKBOXES or control.get('type') != 'CheckBox'):
        return default
    import win32gui
    check()
    owner = win32gui.GetWindow(hwnd, 4)
    if not owner:
        return default
    window = access.uia._identity(owner)
    if access._kind(window) != 'wps':
        return default
    observation, _ = access._observe(window, check, winapp_find=True)
    if (observation.get('blocked_reason') or observation.get('truncated')
            or len(observation.get('dialogs', [])) != 1):
        return default
    dialog = observation['dialogs'][0]
    matches = [c for c in observation['controls'] if c.get('runtime_id') == control.get('runtime_id')
               and c.get('owner_hwnd') == hwnd and c.get('name') == control.get('name')
               and c.get('type') == 'CheckBox']
    if (dialog.get('hwnd') != hwnd or len(matches) != 1
            or not controls._find_checkbox_title(observation, matches[0])):
        return default
    policy = {'schema': 2, 'max_tree_elements': 500, 'owner_window': window, 'dialog_window': dialog,
              'tree_scope': 'owned_find_hwnd_v1'}
    verify_snapshot_policy(policy, hwnd, control)
    return policy


def verify_snapshot_policy(policy, hwnd, control):
    if type(policy) is dict and type(policy.get('schema')) is int and policy['schema'] == 3:
        from . import windows_access as access
        import win32gui
        if (set(policy) != {'schema', 'max_tree_elements', 'tree_scope', 'window'}
                or type(policy['max_tree_elements']) is not int or policy['max_tree_elements'] != 500
                or policy['tree_scope'] != 'native_window_hwnd_v1'
                or type(policy['window']) is not dict or policy['window'].get('hwnd') != hwnd
                or type(control) is not dict or 'owner_hwnd' in control
                or control.get('type') not in {'CheckBox', 'RadioButton', 'TabItem'}
                or access.uia._identity(hwnd) != policy['window'] or win32gui.GetWindow(hwnd, 4)):
            raise ComputerError('windows_mcp_snapshot_policy_invalid')
        point_for(control)
        # A scoped read must never hide a newly opened owned dialog. Native
        # enumeration does not enter any unrelated window's UIA provider.
        owned = []
        def visit(candidate, _):
            if (candidate != hwnd and win32gui.IsWindowVisible(candidate)
                    and access._owned(candidate, hwnd)
                    and win32gui.GetClassName(candidate).casefold() != 'tooltips_class32'):
                owned.append(candidate)
        win32gui.EnumWindows(visit, None)
        if owned:
            raise ComputerError('windows_mcp_snapshot_policy_invalid')
        return policy
    fields = {'schema', 'max_tree_elements', 'owner_window', 'dialog_window'}
    if (type(policy) is not dict or type(policy.get('schema')) is not int or policy['schema'] not in (1, 2)
            or set(policy) != (fields | {'tree_scope'} if policy['schema'] == 2 else fields)
            or type(policy['max_tree_elements']) is not int or policy['max_tree_elements'] not in (500, 1000)):
        raise ComputerError('windows_mcp_snapshot_policy_invalid')
    if policy['schema'] == 2 and (policy['tree_scope'] != 'owned_find_hwnd_v1' or policy['max_tree_elements'] != 500):
        raise ComputerError('windows_mcp_snapshot_policy_invalid')
    if policy['schema'] == 1 and policy['max_tree_elements'] == 500:
        if policy['owner_window'] is not None or policy['dialog_window'] is not None:
            raise ComputerError('windows_mcp_snapshot_policy_invalid')
        return policy
    from . import windows_access as access, windows_controls as controls
    owner, dialog = policy['owner_window'], policy['dialog_window']
    if (type(owner) is not dict or type(dialog) is not dict or dialog.get('hwnd') != hwnd
            or access.uia._identity(owner.get('hwnd')) != owner
            or {k: v for k, v in dialog.items() if k != 'dialog_kind'} != access.uia._identity(hwnd)
            or access._kind(owner) != 'wps' or not access._owned(hwnd, owner['hwnd'])
            or not access._process_owned(dialog, owner)
            or not controls._find_checkbox_title({'application': 'wps', 'dialogs': [dialog]}, control)):
        raise ComputerError('windows_mcp_snapshot_policy_invalid')
    return policy


def point_for(control):
    if type(control) is not dict:
        raise ComputerError('windows_mcp_target_invalid')
    bounds = control.get('bounds')
    if (type(bounds) is not list or len(bounds) != 4 or any(type(v) is not int for v in bounds)
            or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]
            or not control.get('runtime_id') or control.get('password') or control.get('is_password')):
        raise ComputerError('windows_mcp_target_invalid')
    name = control.get('name')
    if type(name) is not str or not name or len(name) > 300 or any(c in name for c in '\r\n"'):
        raise ComputerError('windows_mcp_target_invalid')
    return [(bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2]


def match_snapshot(text, control):
    """Upstream coordinates corroborate native identity; they never authorize it."""
    point_for(control)
    if type(text) is not str or len(text) > LIMIT or '[truncated:' in text or 'Error capturing' in text:
        raise ComputerError('windows_mcp_snapshot_incomplete')
    expected_type = re.sub(r'\s+', '', control['type']).casefold()
    localized = {'复选框': 'checkbox', '单选按钮': 'radiobutton', '选项卡项目': 'tabitem'}
    pattern = re.compile(r'\((-?\d+)\s*,\s*(-?\d+)\)\s+([\w ]+)\s+"([^"\r\n]*)"\s+\[action:')
    matches = []
    l, t, r, b = control['bounds']
    for item in pattern.finditer(text):
        x, y = int(item[1]), int(item[2])
        observed_type = re.sub(r'\s+', '', item[3]).casefold()
        if (item[4] == control['name'] and localized.get(observed_type, observed_type) == expected_type
                and l <= x < r and t <= y < b):
            matches.append([x, y])
    # WPS can expose one popup under both its own and its owner's semantic tree.
    # Identical screen points still undergo a native RuntimeId hit-test before use.
    matches = sorted(set(tuple(point) for point in matches))
    if len(matches) != 1:
        raise ComputerError('windows_mcp_target_unmatched')
    return list(matches[0])


def validate_action(control, action, value):
    point_for(control)
    if action == 'toggle':
        ok = control.get('type') == 'CheckBox' and type(value) is str and value in {'0', '1'}
    elif action == 'select':
        ok = control.get('type') in {'TabItem', 'RadioButton'} and value == ''
    else:
        ok = False
    if not ok:
        raise ComputerError('windows_mcp_action_denied')


def native_guard(hwnd, control, wrapper, point):
    import win32gui
    import win32api
    from pywinauto import Desktop
    if win32gui.GetForegroundWindow() != hwnd:
        raise ComputerError('windows_mcp_foreground_changed')
    if any(win32api.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 4, 16, 17, 18, 91, 92)):
        raise ComputerError('windows_input_busy')
    rect = wrapper.rectangle()
    if [rect.left, rect.top, rect.right, rect.bottom] != control['bounds']:
        raise ComputerError('screen_changed_reobserve')
    hit = Desktop(backend='uia').from_point(*point)
    if list(hit.element_info.runtime_id) != control['runtime_id']:
        raise ComputerError('windows_mcp_point_obscured')
    actual = win32gui.WindowFromPoint(tuple(point))
    if actual != hwnd and not win32gui.IsChild(hwnd, actual):
        raise ComputerError('windows_mcp_point_obscured')


class McpReader:
    def __init__(self, root, *, timeout=12, check=lambda: None):
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise ComputerError('windows_mcp_timeout_invalid')
        self.root, self.timeout, self.check = safe_root(root), timeout, check
        self.process = self.job = self.monitor = None
        self.bound = self.wrapper = None
        self.used = False

    def _wait(self, filename, *, acting=False):
        deadline = time.monotonic() + self.timeout
        while True:
            if acting:
                self.monitor.check()
            else:
                self.check()
            if (self.root.parent / 'cancel.flag').exists():
                raise ComputerError('user_cancelled')
            path = self.root / filename
            if path.is_file():
                if path.stat().st_size > LIMIT:
                    raise ComputerError('windows_mcp_output_limit')
                value = json.loads(path.read_text(encoding='utf-8'))
                if not value.get('ok'):
                    raise ComputerError(value.get('code', 'windows_mcp_failed'))
                return value
            error = self.root / 'error.json'
            if error.is_file():
                raise ComputerError(json.loads(error.read_text(encoding='utf-8')).get('code', 'windows_mcp_failed'))
            if self.process.poll() is not None:
                raise ComputerError('windows_mcp_process_failed')
            if time.monotonic() >= deadline:
                raise ComputerError('windows_mcp_timeout')
            time.sleep(.025)

    def bind(self, hwnd, control, wrapper, *, action):
        if self.process is not None or action not in ROUTES:
            raise ComputerError('windows_mcp_action_denied')
        point = point_for(control)
        native_guard(hwnd, control, wrapper, point)
        executable = verify_runtime()
        policy = snapshot_policy(hwnd, control, self.check)
        self.root.mkdir(parents=True, exist_ok=False)
        write_new(self.root / 'request.json', {'hwnd': hwnd, 'control': control, 'action': action,
                  'provider_binding': PROVIDER_BINDING, 'snapshot_policy': policy})
        (self.root / 'server.toml').write_text('[control]\nenabled = false\n', encoding='utf-8')
        command = [str(executable), '-B', '-m', 'agent_service.windows_mcp_worker', str(self.root)]
        self.process = subprocess.Popen(command, cwd=ROOT, env=environment(self.root, max_tree_elements=policy['max_tree_elements']),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.job = WindowsJob(self.process)
        self.process.stdin.write(b'1')
        self.process.stdin.flush()
        ready = self._wait('ready.json')
        if ready.get('request_sha256') != digest(json.loads((self.root / 'request.json').read_text(encoding='utf-8'))):
            raise ComputerError('windows_mcp_binding_changed')
        point = match_snapshot(ready.get('snapshot'), control)
        self.check()
        native_guard(hwnd, control, wrapper, point)
        self.bound = {'hwnd': hwnd, 'control': deepcopy(control), 'point': point, 'action': action,
                      'snapshot_sha256': sha256(ready['snapshot'].encode()).hexdigest()}
        self.wrapper = wrapper
        write_new(self.root / 'binding.json', self.bound)
        return deepcopy(self.bound)

    def perform_bound(self, hwnd, binding, action, value):
        if self.used or self.bound is None or binding != self.bound or hwnd != binding['hwnd'] or action != binding['action']:
            raise ComputerError('windows_mcp_binding_changed')
        validate_action(binding['control'], action, value)
        self.check()
        native_guard(hwnd, binding['control'], self.wrapper, binding['point'])
        from .windows_mcp_input import PhysicalInputMonitor
        self.monitor = PhysicalInputMonitor()
        self.monitor.start()
        self.check()
        self.monitor.check()
        write_new(self.root / 'dispatch.json', {'binding_sha256': digest(binding), 'action': action,
                  'value': value, 'point': binding['point'], 'hwnd': hwnd})
        self.used = True
        self.process.stdin.write(b'2')
        self.process.stdin.flush()
        result = self._wait('result.json', acting=True)
        self.monitor.check()
        write_new(self.root / 'physical-input.json', self.monitor.proof())
        if result.get('dispatch_sha256') != digest(json.loads((self.root / 'dispatch.json').read_text(encoding='utf-8'))):
            raise ComputerError('windows_mcp_binding_changed')
        return result

    def close(self):
        # Closing the job kills only this operation's MCP tree, including on failed preparation.
        try:
            if self.job:
                self.job.close()
            if self.process is not None:
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait(timeout=3)
                if self.process.stdin:
                    self.process.stdin.close()
        finally:
            if self.monitor:
                try:
                    self.monitor.release_owned_input()
                    if not (self.root / 'physical-input.json').exists():
                        write_new(self.root / 'physical-input.json', self.monitor.proof())
                finally:
                    self.monitor.close()

    def check_input(self):
        if self.monitor:
            self.monitor.check()
