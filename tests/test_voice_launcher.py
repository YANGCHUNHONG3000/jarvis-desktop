"""Supervisor handles native exit codes; no real apps, microphone or network."""
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

from launch_jarvis_voice_cloud import launch


def prepare(tmp_path):
    root = tmp_path/'project with spaces'
    root.mkdir()
    (root/'run_jarvis_voice_cloud.py').write_text('pass', encoding='utf-8')
    (tmp_path/'python.exe').write_bytes(b'offline-test')
    return root, tmp_path/'pythonw.exe'


def test_hidden_native_child_has_explicit_stdio_and_exact_entry(tmp_path):
    root, executable = prepare(tmp_path)
    calls = []
    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        assert not kwargs['stdout'].closed and not kwargs['stderr'].closed
        kwargs['stdout'].write(b'test-child-output')
        return SimpleNamespace(pid=123, wait=lambda: 0)
    assert launch(root=root, executable=executable, popen=popen) == 0
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [str(executable.with_name('python.exe')), '-u', '-X', 'faulthandler', str(root/'run_jarvis_voice_cloud.py')]
    assert kwargs['cwd'] == str(root) and kwargs['shell'] is False
    assert kwargs['stdin'] == subprocess.DEVNULL
    assert kwargs['creationflags'] == subprocess.CREATE_NO_WINDOW
    folder = next((root/'data/voice_launcher').iterdir())
    record = json.loads((folder/'result.json').read_text(encoding='utf-8'))
    assert record['status'] == 'exited' and record['exit_code'] == 0 and record['attempts'] == 1
    assert (folder/'stdout.log').read_bytes() == b'test-child-output'


def test_native_crash_is_recorded_and_shown_once_without_retry(tmp_path):
    root, executable = prepare(tmp_path)
    calls, dialogs = [], []
    def popen(*args, **kwargs):
        calls.append(True)
        return SimpleNamespace(pid=123, wait=lambda: -1073741819)
    assert launch(root=root, executable=executable, popen=popen,
        error_dialog=lambda folder, code: dialogs.append((folder, code))) == -1073741819
    assert len(calls) == len(dialogs) == 1
    record = json.loads((dialogs[0][0]/'result.json').read_text(encoding='utf-8'))
    assert record['status'] == 'failed' and record['exit_code'] == -1073741819


def test_spawn_failure_keeps_trace_and_does_not_retry(tmp_path):
    root, executable = prepare(tmp_path)
    dialogs, calls = [], []
    def popen(*args, **kwargs):
        calls.append(True)
        raise OSError('offline-spawn-test')
    assert launch(root=root, executable=executable, popen=popen,
        error_dialog=lambda folder, code: dialogs.append(folder)) == 1
    assert len(calls) == len(dialogs) == 1
    assert b'offline-spawn-test' in (dialogs[0]/'stderr.log').read_bytes()


def test_check_failure_records_without_interactive_dialog(tmp_path):
    root, executable = prepare(tmp_path)
    assert launch(['--check'], root=root, executable=executable,
        popen=lambda *a, **k: SimpleNamespace(pid=123, wait=lambda: 2),
        error_dialog=lambda *a: pytest.fail('read-only check opened a dialog')) == 2


def test_repeated_user_launches_preserve_distinct_evidence(tmp_path):
    root, executable = prepare(tmp_path)
    for _ in range(2):
        assert launch(root=root, executable=executable,
            popen=lambda *a, **k: SimpleNamespace(pid=123, wait=lambda: 0)) == 0
    assert len(list((root/'data/voice_launcher').iterdir())) == 2
