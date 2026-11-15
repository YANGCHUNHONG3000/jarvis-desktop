"""Isolated read-only verification of a previously saved, unsealed Word copy."""
from importlib.util import find_spec
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
import time

from .computer import ROOT, digest, read_record, write_new
from .office_action_host import SupervisedBackend, execution_fingerprint


def recheck_fingerprint():
    return digest({'base': execution_fingerprint(), **{name: sha256((Path(__file__).parent / name).read_bytes()).hexdigest()
                   for name in ('office_action_recheck.py', 'office_action_recheck_host.py')}})


class RecheckSupervisedBackend(SupervisedBackend):
    def recheck(self, step, source_record, step_dir, prior_dir, stop=lambda: False):
        if not self.pilot: raise ValueError('office_action_pilot_required')
        from run_jarvis_desktop import desktop_python
        root = Path(step_dir)
        write_new(root / 'worker-request.json', {'step': step, 'source': source_record,
            'prior_dir': str(Path(prior_dir).resolve()), 'execution_fingerprint': recheck_fingerprint()})
        env = os.environ.copy()
        roots = {str(Path(find_spec(n).origin).parent.parent) for n in ('lxml', 'openpyxl')}
        env['PYTHONPATH'] = os.pathsep.join([str(ROOT), *sorted(roots), env.get('PYTHONPATH', '')])
        process = subprocess.Popen([desktop_python(), '-B', '-m', 'agent_service.office_action_recheck_host', str(root)],
            cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        deadline = time.monotonic() + 75
        while process.poll() is None and time.monotonic() < deadline: time.sleep(.1)
        if process.poll() is None:
            process.kill(); process.wait(timeout=5)
            raise ValueError('office_action_recheck_timeout')
        result = read_record(root / 'worker-result.json')
        if result.get('state') != 'verified' or result.get('execution_fingerprint') != recheck_fingerprint():
            raise ValueError(result.get('code', 'office_action_recheck_failed'))
        return result['result']

    def verify(self, step, source_record, step_dir, receipt):
        from .office_action_recheck import NativeBackend
        return NativeBackend().verify(step, source_record, step_dir, receipt)


def worker(root):
    from .office_action_recheck import NativeBackend
    root = Path(root).resolve()
    request = read_record(root / 'worker-request.json')
    try:
        if request['execution_fingerprint'] != recheck_fingerprint(): raise ValueError('office_action_recheck_changed')
        result = NativeBackend(pilot=True).recheck(request['step'], request['source'], root, request['prior_dir'])
        if request['execution_fingerprint'] != recheck_fingerprint(): raise ValueError('office_action_recheck_changed')
        outcome = {'state': 'verified', 'result': result, 'execution_fingerprint': recheck_fingerprint()}
    except Exception as exc:
        value = str(exc)
        safe = value if value.isascii() and value.replace('_', '').isalnum() and len(value) < 100 else type(exc).__name__
        outcome = {'state': 'failed', 'code': safe}
        import traceback
        (root / 'worker-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
    write_new(root / 'worker-result.json', outcome)


if __name__ == '__main__': worker(sys.argv[1])
