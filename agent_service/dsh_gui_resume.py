"""Explicit continuation of a GUI task stopped at a proven rejected Office diff."""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json
import math
import os
import sqlite3
import threading
import time

from .computer import ComputerError, digest, read_record, safe_root, write_new
from .run_lifecycle import _lock, _unlock
from .dsh_continuation import ContinuationGuard
from .openmaus_gateway import _encode
from .budget import DEFAULT_LEDGER


def _require(condition, code='dsh_gui_continuation_evidence_changed'):
    if not condition: raise ComputerError(code)


def _read(path):
    value = read_record(path)
    if type(value) is dict and set(value) == {'schema', 'sha256', 'payload'}:
        _require(value['sha256'] == digest(value['payload']))
        return value['payload']
    return value


@contextmanager
def own_parent(root):
    with (root / 'continuation.lease').open('r+b', buffering=0) as stream:
        _lock(stream)
        try: yield stream
        finally: _unlock(stream)


def _snapshot(root, checked):
    paths = {p for p in root.rglob('*') if p.is_file()}
    records = [*checked['input_records'], *checked['office']['current_records']]
    ticket = root / 'gui-ticket.json'
    if ticket.exists(): records += _read(ticket)['records']
    paths.update(Path(r['path']) for r in records)
    return {str(p): ({'lease_file_id': [p.stat().st_dev, p.stat().st_ino], 'size': p.stat().st_size}
                    if p.name == 'lease' or p.suffix == '.lease' else sha256(p.read_bytes()).hexdigest())
            for p in sorted(paths)}


def _verify_snapshot(snapshot):
    for path, expected in snapshot.items():
        path = safe_root(path)
        if type(expected) is dict:
            stat = path.stat()
            _require(expected == {'lease_file_id': [stat.st_dev, stat.st_ino], 'size': stat.st_size})
        else:
            _require(sha256(path.read_bytes()).hexdigest() == expected)


def _segments(root):
    segments, parent = [root], root
    directories = {p for p in (root / 'continuations').glob('*') if p.is_dir()}
    for number in range(1, 9):
        claim_path = parent / 'continuation-child.json'
        if not claim_path.exists(): break
        child = root / 'continuations' / f'{number:04}'
        claim, intent = _read(claim_path), _read(child / 'intent.json')
        _require(claim == {'attempt': str(child), 'intent_sha256': digest(intent)})
        _require(intent['number'] == number and intent['parent'] == str(parent)
                 and intent['parent_result_sha256'] == digest(_read(parent / 'result.json')))
        _verify_snapshot(intent['parent_snapshot'])
        _require((child / 'result.json').is_file(), 'dsh_gui_continuation_pending_unknown')
        segments.append(child); parent = child
    _require(directories == set(segments[1:]))
    return segments


def _usage(segments):
    from .dsh_model_input import verify_input_projection
    calls, reservations, requests = [], set(), set()
    for segment in segments:
        folders = sorted((segment / 'model').glob('call-*'))
        _require(bool(folders), 'dsh_gui_continuation_model_unproven')
        model = _read(segment / 'model' / 'started.json')
        _require(model['proof_kind'] == 'production' and model['automatic_tasks'] is False
                 and type(model['max_model_calls']) is int and len(folders) <= model['max_model_calls'] <= 8,
                 'dsh_gui_continuation_model_unproven')
        for number, folder in enumerate(folders, 1):
            _require(folder.name == f'call-{number:02}' and not (folder / 'unknown.json').exists(),
                     'dsh_gui_continuation_model_unknown')
            intent, result, response = [_read(folder / name) for name in ('intent.json', 'result.json', 'response.json')]
            verify_input_projection(folder, intent)
            request_hash = sha256(_encode(intent['request'])).hexdigest()
            call = result['last_call']; usage = call['usage']
            _require(intent['request_sha256'] == result['request_sha256'] == request_hash
                     and result['state'] == 'completed' and call['state'] == 'settled'
                     and result['response_sha256'] == sha256((folder / 'response.json').read_bytes()).hexdigest()
                     and response['receipt']['request_sha256'] == request_hash
                     and response['receipt']['last_call'] == call and response['usage'] == usage
                     and call['provider'] == 'openai' and call['model'] == call['returned_model']
                     and request_hash not in requests and call['reservation_id'] not in reservations)
            _require(all(type(usage[k]) is int and usage[k] >= 0 for k in
                         ('prompt_tokens', 'completion_tokens', 'total_tokens'))
                     and usage['total_tokens'] == usage['prompt_tokens'] + usage['completion_tokens'])
            _require(result['proof_kind'] == intent['proof_kind'] == response['receipt']['proof_kind'])
            _require(result['proof_kind'] == 'production', 'dsh_gui_continuation_model_unproven')
            with sqlite3.connect(DEFAULT_LEDGER.resolve().as_uri() + '?mode=ro', uri=True) as db:
                db.row_factory = sqlite3.Row
                row = db.execute('SELECT * FROM reservations WHERE id=?', (call['reservation_id'],)).fetchone()
            _require(row is not None and dict(row) == result['ledger_row']
                     and row['settled_at'] is not None and row['charge_micro'] == call['charged_micro']
                     and json.loads(row['usage_json']) == {k: usage[k] for k in
                         ('prompt_tokens', 'completion_tokens', 'total_tokens')})
            requests.add(request_hash); reservations.add(call['reservation_id']); calls.append(call)
    _require(len(calls) <= 8, 'dsh_gui_continuation_limit_reached')
    return {'settled_calls': len(calls), 'total_tokens': sum(c['usage']['total_tokens'] for c in calls),
            'charge_rmb': sum(c['charged_micro'] for c in calls) / 1_000_000,
            'reservation_ids': sorted(reservations), 'unresolved_model_calls': 0}


def inspected(root, checked):
    segments = _segments(root)
    if len(segments) == 1: return checked
    latest = _read(segments[-1] / 'result.json')
    _require(latest.get('mode') == checked['mode'] and not latest.get('inspect_error')
             and not latest.get('office_inspect_error'))
    return {**checked, **latest, 'office': checked['office'],
            **({'desktop': checked['desktop']} if 'desktop' in checked else {}),
            'input_records': checked['input_records'], 'cumulative_usage': _usage(segments),
            'continuation': {'number': len(segments)-1, 'root': str(segments[-1])}}


def _preview(root):
    from . import dsh_gui_run as runner
    started = _read(root / 'run-started.json')
    _require(started.get('continuation_version') == 1, 'dsh_gui_continuation_legacy_read_only')
    checked = runner.inspect(root)
    segments = _segments(root); parent = segments[-1]
    result = _read(parent / 'result.json')
    _require(result.get('status') == 'stopped', 'dsh_gui_continuation_not_paused')
    _require(not result.get('inspect_error') and not result.get('office_inspect_error')
             and checked['office']['blocked_unknown'] is False
             and not checked.get('desktop', {}).get('blocked'))
    requests = sorted((root / 'office' / 'requests').glob('*.intent.json'))
    _require(bool(requests), 'dsh_gui_continuation_boundary_unproven')
    request_path = requests[-1]; request = _read(request_path)
    reply = _read(request_path.with_name(request_path.name.replace('.intent.json', '.result.json')))
    prefix = '' if parent == root else _read(parent / 'intent.json')['namespace']
    _require(request['name'] == 'office_edit' and request['request_id'].startswith(prefix)
             and reply['request_sha256'] == digest(request) and reply['result']['state'] == 'blocked'
             and reply['result']['effects'] == 'none' and reply['result'].get('fatal') is not True
             and reply['result']['code'] in {'dsh_office_review_rejected', 'dsh_office_cancelled'},
             'dsh_gui_continuation_boundary_unproven')
    reviews = [_read(p) for p in sorted((root / 'office').glob('review-*.json'))]
    matches = [r for r in reviews if r['request'] == request_path.name]
    _require(len(matches) == 1 and matches[0]['decision'] == 'rejected'
             and matches[0]['approval'] is None and matches[0]['request_sha256'] == digest(request),
             'dsh_gui_continuation_boundary_unproven')
    review = matches[0]
    _require(not any(_read(p)['request'] == request_path.name for p in (root / 'office').glob('batch-*.json')))
    computer = _read(root / 'office' / 'computer.json')['root']
    _require(not (Path(computer) / 'goals' / (review['plan']['sha256'] + '.run')).exists())
    tools = [_read(p)['payload'] for p in sorted(parent.glob('wire-*.json'))
             if _read(p).get('kind') == 'request' and _read(p).get('request_kind') == 'tool']
    _require(bool(tools) and tools[-1]['name'] == 'office_edit'
             and prefix + tools[-1]['request_id'] == request['request_id'])
    usage = _usage(segments)
    spent = [_read(p / 'result.json').get('elapsed_seconds') for p in segments]
    _require(all(type(s) in (int, float) and math.isfinite(s) and s >= 0 for s in spent))
    desktop_actions = len(list((root / 'desktop').glob('direct-*.json')))
    limits = {'model_calls': 8 - usage['settled_calls'],
              'seconds': round(min(600, started['seconds']) - sum(spent), 3),
              'office_batches': 4 - checked['office']['batch_count'], 'desktop_actions': 6 - desktop_actions}
    _require(limits['model_calls'] > 0 and limits['seconds'] > 0 and limits['office_batches'] > 0
             and limits['desktop_actions'] >= 0, 'dsh_gui_continuation_limit_reached')
    snapshot = _snapshot(root, checked)
    binding = {'configuration': started['scope_sha256'], 'parent': str(parent),
               'parent_result_sha256': digest(result), 'parent_snapshot': snapshot, 'limits': limits}
    return ({'root': str(root), 'token': digest(binding), 'instruction': started['config']['instruction'],
             'windows': deepcopy(started['config'].get('desktop', {}).get('windows', [])),
             'remaining_limits': limits, 'office': checked['office'], 'desktop': checked.get('desktop'),
             'input_records': checked['input_records'], 'parent_segment': 'initial' if parent == root else parent.name,
             'completed_summary': {'office_targets': checked['office']['completed_targets'],
                 'desktop_stages': checked.get('desktop', {}).get('stage', {}).get('completed_stages', [])}},
            binding, checked, segments)


def preview(root):
    with own_parent(root): return _preview(root)[0]


def resume(root, review, *, approval, stop):
    from . import dsh_gui_run as runner
    _require(callable(review) and callable(stop), 'dsh_gui_continuation_input_invalid')
    with own_parent(root) as stream:
        view, binding, checked, segments = _preview(root)
        _require(type(approval) is str and approval == view['token'], 'dsh_gui_continuation_approval_required')
        _require(not stop(), 'dsh_gui_continuation_stopped')
        config = _read(root / 'run-started.json')['config']
        blocked, sources = runner.protected_resources(runner.CLAIMS)
        backend = None
        if 'desktop' in config:
            backend = runner.AutoWindowsBackend(parent=root / ('resume-window-' + str(len(segments))))
            window = config['desktop']['windows'][0]
            runner.validate_resource_access({'blocked_resources': blocked}, window)
            _require(any(digest(w) == digest(window) for w in runner._windows(backend, stop, blocked)),
                     'dsh_gui_window_changed')
            _require(all(r in config['desktop']['scope']['blocked_resources'] for r in blocked),
                     'dsh_gui_continuation_resource_scope_changed')
        parent, number = segments[-1], len(segments)
        attempt = root / 'continuations' / f'{number:04}'
        attempt.mkdir(parents=True, exist_ok=False)
        namespace = f'c{number:04}-'
        intent = {**binding, 'schema': 1, 'number': number, 'namespace': namespace, 'approved_token': approval}
        write_new(attempt / 'intent.json', intent)
        claim = {'attempt': str(attempt), 'intent_sha256': digest(intent)}
        write_new(parent / 'continuation-child.json', claim)
        runner.CLAIMS.mkdir(parents=True, exist_ok=True)
        write_new(runner.CLAIMS / ('gui-' + root.name + '-c' + f'{number:04}.json'),
                  {'output': str(attempt), 'mode': 'dsh-gui-continuation'})
        if 'desktop' in config: write_new(attempt / 'case.json', {'windows': config['desktop']['windows']})
        halted = threading.Event(); deadline = time.monotonic() + view['remaining_limits']['seconds']
        owner_id = (os.fstat(stream.fileno()).st_dev, os.fstat(stream.fileno()).st_ino)
        configurations = {str(root / name): digest(_read(root / name / 'session.json'))
                          for name in ('office', 'desktop') if (root / name / 'session.json').exists()}
        def verify():
            _require(not stop() and time.monotonic() < deadline, 'dsh_continuation_stopped')
            _require(not stream.closed and not (attempt / 'result.json').exists())
            stat = (root / 'continuation.lease').stat()
            _require((stat.st_dev, stat.st_ino) == owner_id
                     and _read(parent / 'continuation-child.json') == claim and _read(attempt / 'intent.json') == intent)
            _verify_snapshot(binding['parent_snapshot'])
        guard = ContinuationGuard(namespace, configurations, verify, halted)
        with guard.activate():
            result = runner._run_segment(attempt, config, review, stop=stop,
                seconds=view['remaining_limits']['seconds'], model_limit=view['remaining_limits']['model_calls'],
                backend=backend, session_root=root, continuation_guard=guard, namespace=namespace,
                context={'completed': view['completed_summary'], 'remaining_limits': view['remaining_limits']}, halted=halted)
        return {**result, 'continuation': {'number': number, 'root': str(attempt)}}
