"""Bounded WorkBuddy-only UI worker; uses pinned upstream UIA and Jarvis guards.

Only operational control names and hashes leave this worker. Document values,
renderer URLs, desktop login state and unrelated conversation text are not saved.
"""
import ctypes
import json
import os
from pathlib import Path
import re
import sys
import time

from .computer import safe_root, write_new
from .workbuddy_bridge import WorkBuddyStore, digest, load_json
from .workbuddy_desktop import acknowledge, desktop_message, drive, ready

PLACEHOLDER = '今天帮你做些什么？@ 添加上下文，/调用技能与指令'


def text(value):
    return value.lstrip('\ufeff').replace('\r\n', '\n').strip()


class NativeUI:
    def __init__(self, executable, executable_sha256, journal=None):
        import win32gui
        import win32process
        import psutil
        import windows_mcp.uia as uia
        from . import windows_input
        self.gui, self.processes, self.psutil, self.uia = win32gui, win32process, psutil, uia
        self.executable = safe_root(executable)
        if (self.executable.name.casefold() != 'workbuddy.exe'
                or digest(self.executable.read_bytes()) != executable_sha256):
            raise ValueError('workbuddy_executable_changed')
        candidates = []
        def visit(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == 'Chrome_WidgetWin_1':
                try:
                    identity = self.identity(hwnd)
                except (OSError, psutil.Error, ValueError):
                    return
                candidates.append(identity)
        win32gui.EnumWindows(visit, None)
        if len(candidates) != 1:
            raise ValueError('workbuddy_window_not_unique')
        self.binding = {**candidates[0], 'executable_sha256': executable_sha256}
        self.hwnd = self.binding['hwnd']
        self.user = windows_input._api()[0]
        from ctypes import wintypes
        self.user.GetLastActivePopup.argtypes = [wintypes.HWND]
        self.user.GetLastActivePopup.restype = wintypes.HWND
        self.epoch = windows_input._epoch(self.user)
        self.journal, self.deadline = journal, time.monotonic() + 45
        self.foreground = False
        self.message = None

    def identity(self, hwnd):
        if (not self.gui.IsWindow(hwnd) or not self.gui.IsWindowVisible(hwnd)
                or self.gui.GetClassName(hwnd) != 'Chrome_WidgetWin_1'
                or self.gui.GetWindowText(hwnd) != 'WorkBuddy'):
            raise ValueError('workbuddy_window_changed')
        pid = self.processes.GetWindowThreadProcessId(hwnd)[1]
        process = self.psutil.Process(pid)
        if safe_root(process.exe()) != self.executable:
            raise ValueError('workbuddy_process_mismatch')
        return {'hwnd': hwnd, 'pid': pid, 'created': process.create_time(), 'image': str(self.executable)}

    def check(self):
        from .windows_input import _epoch
        if self.journal and (self.journal / 'cancel.flag').exists():
            raise ValueError('workbuddy_ui_cancelled')
        if time.monotonic() > self.deadline:
            raise ValueError('workbuddy_ui_timeout')
        if self.identity(self.hwnd) != {k: self.binding[k] for k in ('hwnd', 'pid', 'created', 'image')}:
            raise ValueError('workbuddy_window_changed')
        if (not self.gui.IsWindowEnabled(self.hwnd)
                or self.user.GetLastActivePopup(self.hwnd) != self.hwnd):
            raise ValueError('workbuddy_modal_or_window_changed')
        if self.foreground and self.gui.GetForegroundWindow() != self.hwnd:
            raise ValueError('workbuddy_foreground_changed')
        actual_epoch = _epoch(self.user)
        if actual_epoch != self.epoch:
            error = ValueError('workbuddy_user_input_detected')
            error.input_diagnostic = {'expected_epoch': self.epoch, 'observed_epoch': actual_epoch,
                                      'foreground': self.gui.GetForegroundWindow()}
            raise error

    def scan(self):
        self.check()
        root = self.uia.ControlFromHandle(self.hwnd)
        stack, visited, controls = [(root, 0)], 0, {'edit': [], 'send': [], 'new': [], 'stop': []}
        home, echoes = False, 0
        while stack:
            self.check()
            node, depth = stack.pop()
            visited += 1
            if visited > 2500 or depth > 25:
                raise ValueError('workbuddy_ui_tree_incomplete')
            if node.IsPassword:
                raise ValueError('workbuddy_protected_control')
            kind = node.ControlTypeName
            name = node.Name if kind in {'ButtonControl', 'TabItemControl', 'TextControl'} else ''
            visible = not node.IsOffscreen
            if kind == 'TextControl':
                home |= visible and name == 'WorkBuddy, 我帮你'
                if self.message is not None and text(name) == self.message:
                    echoes += 1
            editable = (kind == 'EditControl' and node.Element.CurrentIsKeyboardFocusable
                        and node.Element.CurrentFrameworkId == 'Chrome'
                        and node.Element.CurrentAriaRole == 'textbox')
            role = ('edit' if editable else
                    'send' if kind == 'ButtonControl' and name == '发送' else
                    'stop' if kind == 'ButtonControl' and name == '停止' else
                    'new' if kind in {'TabItemControl', 'ButtonControl'} and name == '新建任务' else None)
            if role and visible:
                rect = node.BoundingRectangle
                if rect.right > rect.left and rect.bottom > rect.top:
                    controls[role].append((node, {'runtime_id': list(node.GetRuntimeId()),
                        'rect': [rect.left, rect.top, rect.right, rect.bottom],
                        'enabled': bool(node.IsEnabled)}))
            stack.extend((child, depth + 1) for child in reversed(node.GetChildren()))
        self.check()
        value, empty = None, False
        if len(controls['edit']) == 1:
            editor = controls['edit'][0][0]
            value_pattern = editor.GetPattern(self.uia.PatternId.ValuePattern)
            if value_pattern is not None and not value_pattern.IsReadOnly:
                value = value_pattern.Value
            else:
                pattern = editor.GetPattern(self.uia.PatternId.TextPattern)
                if pattern is not None:
                    value = pattern.DocumentRange.GetText(20001)
            if not isinstance(value, str) or len(value) > 20000:
                raise ValueError('workbuddy_editor_value_unavailable')
            raw = value
            value = text(value)
            disabled_send = not any(item[1]['enabled'] for item in controls['send'])
            empty = raw in {'', '\ufeff'} or (raw.startswith('\ufeff') and value == PLACEHOLDER and disabled_send)
            if empty:
                value = ''
        state = {'complete': True, 'nodes': visited, 'home': home, 'echo_count': echoes,
            'busy': any(item[1]['enabled'] for item in controls['stop']),
            'edit_count': len(controls['edit']), 'send_count': len(controls['send']),
            'new_task_count': len(controls['new']), 'draft_empty': empty,
            'draft_sha256': digest(value.encode()) if value is not None else None,
            'draft_characters': len(value) if value is not None else None,
            'send_enabled': len(controls['send']) == 1 and controls['send'][0][1]['enabled']}
        return state, controls

    def snapshot(self):
        return self.scan()[0]

    def activate(self):
        self.check()
        if self.gui.IsIconic(self.hwnd):
            self.gui.ShowWindow(self.hwnd, 9)
        self.gui.SetForegroundWindow(self.hwnd)
        self.foreground = True
        self.check()
        return {'foreground_verified': True}

    def click(self, role, message=None):
        from .windows_pointer import guarded_click
        state, controls = self.scan()
        if len(controls[role]) != 1:
            raise ValueError('workbuddy_target_not_unique')
        node, expected = controls[role][0]
        if not expected['enabled']:
            raise ValueError('workbuddy_target_disabled')
        if role == 'new':
            ready(state)
        elif role == 'edit':
            ready(state, home=True)
        else:
            ready(state, home=True, message=message)
        def guard():
            state, current = self.scan()
            if len(current[role]) != 1 or current[role][0][1] != expected:
                raise ValueError('workbuddy_target_changed')
            ready(state, home=role != 'new', message=message)
        left, top, right, bottom = expected['rect']
        x, y = (left + right) // 2, (top + bottom) // 2
        if role == 'edit':
            x, y = left + min(20, (right - left) // 2), top + min(20, (bottom - top) // 2)
        self.epoch = guarded_click(self.hwnd, x, y, check=guard,
            should_stop=lambda: bool(self.journal and (self.journal / 'cancel.flag').exists()), timeout=2)
        return {'runtime_id': expected['runtime_id'], 'point': [x, y], 'input_epoch': self.epoch}

    def new_task(self):
        return self.click('new')

    def wait_for(self, predicate):
        limit = min(self.deadline, time.monotonic() + 12)
        while True:
            state = self.snapshot()
            if predicate(state):
                return state
            if time.monotonic() >= limit:
                raise ValueError('workbuddy_ui_readback_timeout')
            time.sleep(.15)

    def wait_home(self):
        return self.wait_for(lambda state: state['home'] and state['draft_empty'])

    def compose(self, message):
        import win32clipboard
        from .windows_input import send_paste
        self.click('edit')
        ready(self.snapshot(), home=True)
        self.check()
        win32clipboard.OpenClipboard(self.hwnd)
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(13, message)  # CF_UNICODETEXT, no prior clipboard read.
        finally:
            win32clipboard.CloseClipboard()
        sequence = self.user.GetClipboardSequenceNumber()
        def guard():
            ready(self.snapshot(), home=True)
            if self.user.GetClipboardSequenceNumber() != sequence:
                raise ValueError('workbuddy_clipboard_changed')
        self.epoch = send_paste(self.hwnd, check=guard,
            should_stop=lambda: bool(self.journal and (self.journal / 'cancel.flag').exists()), timeout=2)
        self.message = message
        return {'message_sha256': digest(message.encode()), 'input_epoch': self.epoch}

    def wait_composed(self, message):
        expected = digest(message.encode())
        return self.wait_for(lambda state: state['draft_sha256'] == expected and state['send_enabled'])

    def send(self, message):
        return self.click('send', message)

    def wait_ack(self, message):
        state = self.wait_for(lambda state: state['echo_count'] == 1 and state['draft_empty'] and not state['home'])
        return {**state, 'message_sha256': digest(message.encode())}


def main():
    from .run_lifecycle import _lock, _unlock
    from .windows_mcp import verify_runtime
    verify_runtime()
    journal = safe_root(sys.argv[1])
    if re.fullmatch('ui-[0-9a-f]{12}', journal.name) is None:
        raise ValueError('workbuddy_worker_location_invalid')
    request = load_json(journal / 'worker-request.json')
    store = WorkBuddyStore(request['base'])
    if store.folder(request['task_id']) != journal.parent:
        raise ValueError('workbuddy_worker_location_invalid')
    # Initialize the true worker's USER queue before the parent grants foreground.
    from ctypes import wintypes
    msg = wintypes.MSG()
    ctypes.windll.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
    write_new(journal / 'worker-ready.json', {'pid': os.getpid()})
    if sys.stdin.buffer.read(1) != b'1':
        return
    try:
        lock_path = safe_root(store.base / '.desktop.lock')
        with lock_path.open('a+b') as stream:
            if stream.seek(0, 2) == 0:
                stream.write(b'0')
                stream.flush()
            _lock(stream)
            try:
                ui = NativeUI(request['executable'], request['executable_sha256'], journal)
                if request.get('operation') == 'reconcile':
                    originals = [p for p in journal.parent.glob('ui-*')
                                 if (p / '04-send-result.json').exists()]
                    if len(originals) != 1 or load_json(originals[0] / 'binding.json') != ui.binding:
                        raise ValueError('workbuddy_original_send_not_verified')
                    ui.message = desktop_message(store, request['task_id'])
                    result = acknowledge(store, request['task_id'], ui)
                    write_new(journal / 'readonly-reconciliation.json', {
                        'original_journal': originals[0].name, 'result': result})
                else:
                    drive(store, request['task_id'], ui, journal)
            finally:
                _unlock(stream)
    except Exception as exc:
        code = str(exc)
        if not re.fullmatch('workbuddy_[a-z0-9_]+', code):
            code = 'workbuddy_ui_outcome_unknown'
        write_new(journal / 'error.json', {'code': code, 'error_type': type(exc).__name__,
                  'input_diagnostic': getattr(exc, 'input_diagnostic', None)})


if __name__ == '__main__':
    main()
