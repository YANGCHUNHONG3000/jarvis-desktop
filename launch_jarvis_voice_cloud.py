"""No-console desktop supervisor. Heavy native libraries run in python.exe.

Native dependencies initialize on the child's main thread before the GUI.
Each launch keeps its own diagnostics and never retries. The voice application
owns microphone standby when its explicit local wake preference is enabled.
"""
from datetime import datetime, timezone
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import uuid

ROOT = Path(__file__).resolve().parent


def show_error(folder, code):
    import tkinter as tk
    from tkinter import messagebox
    window = tk.Tk()
    window.withdraw()
    try:
        messagebox.showerror('Jarvis 语音启动失败',
            f'语音窗口未能正常启动或运行（退出码 {code}）。\n'
            f'没有自动重试。错误记录保存在：\n{folder}', parent=window)
    finally:
        window.destroy()


def launch(arguments=(), *, root=ROOT, executable=None, popen=None, error_dialog=show_error):
    root = Path(root).resolve()
    executable = Path(executable or sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    entry = root/'run_jarvis_voice_cloud.py'
    profile = os.environ.get('JARVIS_VOICE_HOME')
    if '--user-data' in arguments:
        profile = arguments[list(arguments).index('--user-data')+1]
    folder = (Path(profile) if profile else root)/'data/voice_launcher'/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-')+uuid.uuid4().hex[:12])
    folder.mkdir(parents=True, exist_ok=False)
    record = {'schema': 1, 'supervisor_pid': os.getpid(), 'entry': str(entry),
              'status': 'starting', 'attempts': 1, 'started_utc': datetime.now(timezone.utc).isoformat()}

    def save():
        temp = folder/'result.tmp'
        temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        temp.replace(folder/'result.json')

    save()
    code = 1
    with (folder/'stdout.log').open('xb') as output, (folder/'stderr.log').open('xb') as errors:
        try:
            if not executable.is_file() or not entry.is_file():
                raise FileNotFoundError('voice_launcher_python_or_entry_missing')
            record['entry_sha256'] = sha256(entry.read_bytes()).hexdigest()
            record['supervisor_sha256'] = sha256(Path(__file__).read_bytes()).hexdigest()
            child = (popen or subprocess.Popen)(
                [str(executable), '-u', '-X', 'faulthandler', str(entry), *arguments],
                cwd=str(root), stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                shell=False)
            record.update(status='running', child_pid=child.pid)
            save()
            code = child.wait()
            record.update(status='exited' if code == 0 else 'failed', exit_code=code)
        except Exception as exc:
            errors.write(traceback.format_exc().encode('utf-8'))
            errors.flush()
            record.update(status='failed', exit_code=code, error_type=type(exc).__name__)
        finally:
            record['finished_utc'] = datetime.now(timezone.utc).isoformat()
            save()
    if code and '--check' not in arguments:
        error_dialog(folder, code)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--manual', action='store_true')
    parser.add_argument('--setup', action='store_true')
    parser.add_argument('--user-data')
    args = parser.parse_args()
    arguments = [name for name in ('--check', '--manual', '--setup') if getattr(args, name[2:])]
    if args.user_data:
        arguments += ['--user-data',args.user_data]
    return launch(arguments)


if __name__ == '__main__':
    raise SystemExit(main())
