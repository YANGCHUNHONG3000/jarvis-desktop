"""Bounded native Office worker, reusing the installed desktop interpreter."""
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .computer import ROOT, read_record, write_new
from .office_action_native import NativeBackend


def execution_fingerprint():
    from hashlib import sha256
    from .computer import digest
    base = Path(__file__).parent
    names = ('office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
             'office_edit.py', 'office_source.py', 'windows_access.py')
    return digest({name: sha256((base / name).read_bytes()).hexdigest() for name in names})


class SupervisedBackend(NativeBackend):
    def execute(self, step, source_record, step_dir, stop=lambda: False):
        if not self.pilot:
            raise ValueError('office_action_pilot_required')
        from run_jarvis_desktop import desktop_python
        root = Path(step_dir)
        write_new(root / 'worker-request.json', {'step': step, 'source': source_record,
                                               'execution_fingerprint': execution_fingerprint()})
        env = os.environ.copy()
        roots = {str(Path(find_spec(name).origin).parent.parent) for name in ('lxml', 'openpyxl')}
        env['PYTHONPATH'] = os.pathsep.join([str(ROOT), *sorted(roots), env.get('PYTHONPATH', '')])
        process = subprocess.Popen([desktop_python(), '-B', '-m', 'agent_service.office_action_host', str(root)],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + 90
        while process.poll() is None and time.monotonic() < deadline:
            # A requested pause is consumed at the batch boundary, not halfway
            # through an irreversible native save. Deadline still bounds hangs.
            time.sleep(.1)
        if process.poll() is None:
            process.kill(); process.wait(timeout=5)
            raise ValueError('office_action_worker_timeout_unknown')
        outcome = read_record(root / 'worker-result.json')
        if outcome.get('state') != 'verified' or outcome.get('execution_fingerprint') != execution_fingerprint():
            raise ValueError(outcome.get('code', 'office_action_worker_failed'))
        return outcome['result']


def worker(root):
    root = Path(root).resolve()
    request = read_record(root / 'worker-request.json')
    try:
        if request.get('execution_fingerprint') != execution_fingerprint():
            raise ValueError('office_action_execution_changed')
        result = NativeBackend(pilot=True).execute(request['step'], request['source'], root)
        if request['execution_fingerprint'] != execution_fingerprint():
            raise ValueError('office_action_execution_changed')
        outcome = {'state': 'verified', 'result': result, 'execution_fingerprint': execution_fingerprint()}
    except Exception as exc:
        value = str(exc)
        safe = value if value.isascii() and value.replace('_', '').isalnum() and len(value) < 100 else type(exc).__name__
        outcome = {'state': 'failed', 'code': safe}
        # Local diagnostic, no credentials/model output involved.
        import traceback
        (root / 'worker-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
    write_new(root / 'worker-result.json', outcome)


if __name__ == '__main__':
    worker(sys.argv[1])
