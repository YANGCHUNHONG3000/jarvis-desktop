"""One explicit WorkBuddy UI submission, using the existing isolated UIA runtime.

This is a fixed client adapter, not permission to operate arbitrary windows.
The real UI worker owns every WorkBuddy input; no development tool relays it.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from .computer import safe_root, write_new
from .workbuddy_bridge import WorkBuddyStore, digest, load_json, now


def desktop_executable():
    if os.name != 'nt':
        raise ValueError('workbuddy_windows_required')
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r'Software\Classes\workbuddy\shell\open\command') as key:
                command = winreg.QueryValueEx(key, None)[0]
            match = re.match(r'^"([^"]+\.exe)"', command, re.I)
            if match:
                path = safe_root(match[1])
                if path.name.lower() == 'workbuddy.exe' and path.is_file():
                    return path
        except OSError:
            pass
    raise ValueError('workbuddy_registered_application_required')


def desktop_message(store, task_id):
    # Single-line paste avoids Enter semantics and preserves every content byte.
    return 'Jarvis外包任务 ' + task_id + '。 ' + store.message(task_id).replace('\r', '').replace('\n', ' ')


def ready(state, *, home=False, message=None):
    if (state.get('complete') is not True or state.get('busy') is not False
            or state.get('edit_count') != 1 or state.get('send_count') != 1
            or state.get('new_task_count') != 1):
        raise ValueError('workbuddy_ui_not_ready')
    if home and state.get('home') is not True:
        raise ValueError('workbuddy_new_task_not_verified')
    if message is None:
        if state.get('draft_empty') is not True or state.get('send_enabled') is not False:
            raise ValueError('workbuddy_existing_draft')
    elif state.get('draft_sha256') != digest(message.encode('utf-8')) or state.get('send_enabled') is not True:
        raise ValueError('workbuddy_composed_message_changed')


def drive(store, task_id, ui, journal):
    """Activate/read first; claim before any task-changing input; never retry it."""
    if store.inspect(task_id)['status'] != 'prepared':
        raise ValueError('workbuddy_already_claimed')
    write_new(journal / 'binding.json', ui.binding)

    def step(name, operation):
        store.request(task_id)
        write_new(journal / (name + '-intent.json'), {'at': now(), 'task_id': task_id})
        result = operation()
        write_new(journal / (name + '-result.json'), {'at': now(), 'result': result})
        return result

    step('01-activate', ui.activate)
    initial = ui.snapshot()
    write_new(journal / 'preflight.json', initial)
    ready(initial)
    message = desktop_message(store, task_id)
    store.claim(task_id, 'desktop-ui')
    step('02-new-task', ui.new_task)
    ready(ui.wait_home(), home=True)
    step('03-compose', lambda: ui.compose(message))
    composed = ui.wait_composed(message)
    ready(composed, home=True, message=message)
    write_new(journal / 'composed.json', composed)
    step('04-send', lambda: ui.send(message))
    return acknowledge(store, task_id, ui)


def acknowledge(store, task_id, ui):
    """Read-only delivery verification. Never navigates, pastes or sends."""
    root = store.folder(task_id)
    claim = load_json(root / 'dispatch-claim.json')
    if claim.get('transport') != 'desktop-ui':
        raise ValueError('workbuddy_desktop_claim_required')
    message = desktop_message(store, task_id)
    acknowledgement = ui.wait_ack(message)
    if (acknowledgement.get('message_sha256') != digest(message.encode('utf-8'))
            or acknowledgement.get('echo_count') != 1 or acknowledgement.get('draft_empty') is not True
            or acknowledgement.get('home') is not False):
        raise ValueError('workbuddy_send_outcome_unknown')
    result = {'id': task_id, 'transport': 'desktop-ui', 'at': now(),
              'message_sha256': digest(message.encode('utf-8')),
              'worker_pid': os.getpid(), 'binding': ui.binding,
              'acknowledgement': acknowledgement}
    write_new(root / 'desktop-result.json', result)
    return result


def dispatch_desktop(store, task_id, *, stop_event=None, reconcile=False):
    """Launch a bounded owned child without model keys or desktop credentials."""
    from .windows_mcp import verify_runtime, environment
    from .process import WindowsJob
    state = store.inspect(task_id)
    if not reconcile and state['status'] != 'prepared':
        raise ValueError('workbuddy_already_claimed')
    if reconcile:
        if (store.folder(task_id) / 'desktop-result.json').exists():
            return state
        claim = load_json(store.folder(task_id) / 'dispatch-claim.json')
        if claim.get('transport') != 'desktop-ui':
            raise ValueError('workbuddy_desktop_claim_required')
    python = verify_runtime()
    executable = desktop_executable()
    root = store.folder(task_id)
    journal = root / ('ui-' + uuid.uuid4().hex[:12])
    journal.mkdir()
    write_new(journal / 'worker-request.json', {'task_id': task_id, 'base': str(store.base),
        'executable': str(executable), 'executable_sha256': digest(executable.read_bytes()),
        'operation': 'reconcile' if reconcile else 'dispatch'})
    command = [str(python), '-B', '-m', 'agent_service.workbuddy_desktop_native', str(journal)]
    process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
        env=environment(journal), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    owner = None
    deadline = time.monotonic() + 55
    try:
        owner = WindowsJob(process)
        ready_file = journal / 'worker-ready.json'
        while not ready_file.exists():
            if process.poll() is not None or time.monotonic() > deadline:
                raise ValueError('workbuddy_ui_worker_failed')
            if stop_event is not None and stop_event.is_set():
                raise ValueError('workbuddy_ui_cancelled')
            time.sleep(.05)
        # The virtualenv launcher PID can differ from the UIA executor's PID.
        import ctypes
        if not reconcile:
            ctypes.windll.user32.AllowSetForegroundWindow(load_json(ready_file)['pid'])
        process.stdin.write(b'1')
        process.stdin.flush()
        while process.poll() is None:
            if stop_event is not None and stop_event.is_set():
                (journal / 'cancel.flag').touch(exist_ok=True)
                raise ValueError('workbuddy_ui_cancelled')
            if time.monotonic() > deadline:
                raise ValueError('workbuddy_ui_outcome_unknown')
            time.sleep(.1)
        if (journal / 'error.json').exists():
            raise ValueError(load_json(journal / 'error.json')['code'])
        if process.returncode != 0 or not (root / 'desktop-result.json').exists():
            raise ValueError('workbuddy_ui_outcome_unknown')
        return store.inspect(task_id)
    finally:
        if owner is not None:
            owner.close()
        elif process.poll() is None:
            process.terminate()
        if process.stdin:
            process.stdin.close()


def wait_and_collect(store, task_id, *, seconds=180, stop_event=None):
    """Only local reads after dispatch; timeout never creates another message."""
    deadline = time.monotonic() + seconds
    while True:
        if stop_event is not None and stop_event.is_set():
            raise ValueError('workbuddy_result_wait_cancelled')
        state = store.inspect(task_id)
        if state['status'] in {'verified_result', 'collected'}:
            return store.collect(task_id)
        if time.monotonic() >= deadline:
            raise ValueError('workbuddy_result_wait_timeout')
        time.sleep(.5)
