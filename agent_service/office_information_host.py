"""Parent-supervised, read-only Office information capability probe."""
import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from .computer import ComputerError, digest
from .office_host import ROOT, _stop_worker, _write_new
from . import office_source

_OPEN_WORKERS = {}


def _read(path):
    if office_source._linked(path) or path.stat().st_size > 1_000_000:
        raise ComputerError('office_information_record_invalid')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def probe_supervised(window, directory, *, stop=lambda: False, timeout=25):
    return _supervised({'operation': 'discover', 'window': window}, directory,
                       stop=stop, timeout=timeout)


def _discovery(window, check):
    from .office_information import OPTIONAL_DISCOVERY_REJECTIONS, provider_binding
    from .office_information_native import probe
    from .computer_uia import _recheck
    adapter = provider_binding()
    try:
        result = probe(window, check)
    except ComputerError as exc:
        if str(exc) not in OPTIONAL_DISCOVERY_REJECTIONS:
            raise
        result = {'schema': 1, 'operation': 'discover', 'effects': 'none',
                  'window': _recheck(window), 'registered': [],
                  'not_applicable': {'reason': str(exc)}}
    result['adapter'] = adapter
    return result


def information_supervised(request, directory, *, stop=lambda: False, timeout=25):
    if request.get('phase') == 'open':
        return open_supervised(request['window'], request['binding']['document'],
                               'statistics', directory, stop=stop, timeout=min(timeout, 30),
                               lifetime=120, _request=request)
    return _supervised(request, directory, stop=stop, timeout=timeout)


def _supervised(request, directory, *, stop=lambda: False, timeout=25):
    from run_jarvis_desktop import desktop_python
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        raise ComputerError('office_information_deadline_invalid')
    directory = Path(directory).absolute()
    if not directory.is_dir() or office_source._linked(directory):
        raise ComputerError('office_information_directory_invalid')
    directory = directory.resolve()
    if stop():
        raise ComputerError('office_information_cancelled')
    request = deepcopy(request)
    request_sha = digest(request).encode('ascii')
    _write_new(directory / 'native-request.json', request)
    options = dict(cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=dict(os.environ, PYTHONIOENCODING='utf-8',
                                                       PYTHONPATH=str(ROOT)))
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    command = [desktop_python(), '-B', '-m',
        'agent_service.office_information_host', '--worker', str(directory),
        '--seconds', str(timeout)]
    if request.get('operation') == 'information' and request.get('phase') != 'inspect':
        command.extend(['--publication', str(directory)])
    process = subprocess.Popen(command, **options)
    until = time.monotonic() + timeout
    try:
        process.stdin.write(b'1' + request_sha)
        process.stdin.flush()
        while process.poll() is None:
            if stop() or time.monotonic() >= until:
                _stop_worker(process)
                raise ComputerError('office_information_cancelled' if stop()
                                    else 'office_information_timeout')
            time.sleep(.05)
        result = _read(directory / 'native-result.json')
        if process.returncode or result.get('ok') is not True:
            raise ComputerError(result.get('code', 'office_information_probe_failed'))
        if stop() or time.monotonic() >= until:
            raise ComputerError('office_information_cancelled')
        return result['result']
    finally:
        if process.poll() is None:
            _stop_worker(process)
        process.stdin.close()


def open_supervised(window, expected_document, feature, directory, *, stop=lambda: False,
                    timeout=20, lifetime=60, _request=None):
    """Dispatch at most once and return once the new owned panel is observed.

    A modal COM call remains in its original bounded worker. The parent keeps
    the pipe open while alive; no second dispatch or automatic dialog cleanup.
    """
    from run_jarvis_desktop import desktop_python
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 30
            or type(lifetime) not in (int, float) or not math.isfinite(lifetime)
            or not timeout <= lifetime <= 120 or feature != 'statistics'):
        raise ComputerError('office_information_request_invalid')
    directory = Path(directory).absolute()
    if not directory.is_dir() or office_source._linked(directory):
        raise ComputerError('office_information_directory_invalid')
    if stop():
        raise ComputerError('office_information_cancelled')
    directory = directory.resolve()
    published = directory
    request = deepcopy(_request or {'operation': 'open', 'window': window,
               'feature': feature, 'document': expected_document})
    request_sha = digest(request).encode('ascii')
    if _request is not None:
        from .computer import safe_root
        directory = safe_root(ROOT / 'data' / 'office_information_workers' / uuid.uuid4().hex)
        directory.mkdir(parents=True, exist_ok=False)
        _write_new(published / 'native-request.json', request)
        _write_new(published / 'native-worker-location.json', {'root': str(directory)})
        _write_new(directory / 'native-publication.json',
                   {'directory': str(published), 'request_sha': digest(request)})
    _write_new(directory / 'native-request.json', request)
    options = dict(cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env=dict(os.environ, PYTHONIOENCODING='utf-8',
                                                       PYTHONPATH=str(ROOT)))
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    command = [desktop_python(), '-B', '-m',
        'agent_service.office_information_host', '--worker', str(directory),
        '--seconds', str(lifetime)]
    if _request is not None:
        command.extend(['--publication', str(published)])
    process = subprocess.Popen(command, **options)
    until = time.monotonic() + timeout
    keep = False
    try:
        process.stdin.write(b'1' + request_sha)
        process.stdin.flush()
        while True:
            if stop() or time.monotonic() >= until:
                raise ComputerError('office_information_open_unknown' if
                    (directory / 'native-intent.json').exists() else 'office_information_open_timeout')
            opened = directory / 'native-open-result.json'
            if opened.exists():
                result = _read(opened)
                if result.get('state') != 'opened':
                    raise ComputerError(result.get('code', 'office_information_open_unknown'))
                result['worker'] = _read(directory / 'native-worker.json')
                _write_new(directory / 'parent-open-result.json', result)
                if _request is not None:
                    for name in ('native-open-result.json', 'native-worker.json'):
                        _write_new(published / name, _read(directory / name))
                    result = {'window': window, 'document': expected_document,
                        'capability_id': 'word.statistics', 'phase': 'open', 'verified': True,
                        'resource': result['panel'], 'value': None,
                        'source': 'native_COM_WordCount_and_OS_owner_panel_identity',
                        'worker': dict(result['worker'], live_root=str(directory)),
                        'dispatch_count': 1,
                        'adapter': request['adapter'],
                        'scope': _read(published / 'native-intent.json')['scope']}
                    _write_new(published / 'native-outcome.json', {'ok': True, 'result': result})
                if process.poll() is None:
                    _OPEN_WORKERS[str(directory)] = process
                    keep = True

                    def reap():
                        process.wait()
                        process.stdin.close()
                        _OPEN_WORKERS.pop(str(directory), None)

                    threading.Thread(target=reap, daemon=True).start()
                return result
            if process.poll() is not None:
                result = _read(directory / 'native-result.json')
                raise ComputerError(result.get('code', 'office_information_open_unknown'))
            time.sleep(.05)
    finally:
        if not keep:
            if process.poll() is None:
                _stop_worker(process)
            process.stdin.close()


def _read_handshake(stream):
    marker = stream.read(1)
    expected_sha = stream.read(64)
    if (marker != b'1' or len(expected_sha) != 64
            or any(character not in b'0123456789abcdef' for character in expected_sha)):
        raise ComputerError('office_information_handshake_invalid')
    return expected_sha.decode('ascii')


def _verify_request_expectation(request, expected_sha):
    if digest(request) != expected_sha:
        raise ComputerError('office_information_request_changed')


def worker(directory, seconds, publication=None):
    directory = Path(directory).absolute()
    if office_source._linked(directory) or not directory.is_dir():
        return 2
    try:
        expected_sha = _read_handshake(sys.stdin.buffer)
    except ComputerError:
        return 2
    cancelled, finished = threading.Event(), threading.Event()
    until = time.monotonic() + seconds

    def watch_parent():
        os.read(sys.stdin.fileno(), 1)
        if not finished.is_set():
            cancelled.set()

    def watchdog():
        while not finished.wait(.1):
            if cancelled.is_set() or time.monotonic() > until + 1:
                os._exit(2)

    def check():
        if cancelled.is_set() or time.monotonic() >= until:
            raise ComputerError('office_information_cancelled')

    threading.Thread(target=watch_parent, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        request = _read(directory / 'native-request.json')
        _verify_request_expectation(request, expected_sha)
        if type(request) is not dict or request.get('operation') not in {'discover', 'open', 'information', 'diagnostic'}:
            raise ComputerError('office_information_request_invalid')
        expected = ({'operation', 'window'} if request['operation'] == 'discover'
                    else {'operation', 'window', 'document', 'feature'} if request['operation'] == 'open'
                    else {'operation', 'window', 'open_root', 'phase'} if request['operation'] == 'diagnostic'
                    else {'operation', 'window', 'binding', 'capability_id', 'phase', 'desired', 'resource', 'adapter'})
        if request.get('phase') == 'inspect':
            expected.add('desired_phase')
        elif request['operation'] == 'information':
            expected.add('dispatch')
        if set(request) != expected:
            raise ComputerError('office_information_request_invalid')
        from .computer_uia import _native
        from .office_information_native import probe, open_panel, information_phase, diagnostic_phase
        with _native():
            import win32api
            import win32process
            handle = win32api.GetCurrentProcess()
            _write_new(directory / 'native-worker.json', {'pid': os.getpid(),
                'created': str(win32process.GetProcessTimes(handle)['CreationTime'])})
            if request['operation'] == 'discover':
                result = _discovery(request['window'], check)
            elif request['operation'] == 'open':
                result = open_panel(request['window'], request['document'],
                                    request['feature'], directory, check)
            elif request['operation'] == 'diagnostic':
                result = diagnostic_phase(request, directory, check)
            else:
                result = information_phase(request, directory, check, operation_root=publication)
        check()
        if request['operation'] in {'information', 'diagnostic'} and request.get('phase') != 'open':
            _write_new(directory / 'native-outcome.json', {'ok': True, 'result': result})
        _write_new(directory / 'native-result.json', {'ok': True, 'result': result})
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, ComputerError) else 'office_information_probe_unknown'
        _write_new(directory / 'native-result.json', {'ok': False, 'code': code})
        return 1
    finally:
        finished.set()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', type=Path, required=True)
    parser.add_argument('--seconds', type=float, required=True)
    parser.add_argument('--publication', type=Path)
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 120:
        return 2
    return worker(args.worker, args.seconds, args.publication)


if __name__ == '__main__':
    raise SystemExit(main())
