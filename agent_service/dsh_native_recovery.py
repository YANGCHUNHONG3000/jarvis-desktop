"""Read-only proof checks for a new native run's preflight-only interruption.

This never opens a gateway or changes/unblocks a source run. A caller must also
validate its upstream session and tool receipts before granting read-only scope.
Legacy failures lack a phase proof and are intentionally ineligible.
"""
from hashlib import sha256
import json
from pathlib import Path

from .dsh_native_gateway import encoded, input_policy, PREFLIGHT_FAILURE, MAX_PREFLIGHT_ATTEMPTS
from .dsh_native_input import VERSION


def _read(path):
    if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
        raise ValueError('native_recovery_link_rejected')
    value = json.loads(path.read_text('utf-8'))
    if type(value) is not dict:
        raise ValueError('native_recovery_record_invalid')
    return value


def validate_projection(folder, intent, request, *, policy=VERSION):
    from .dsh_native_input import project_request
    wire = _read(folder / 'wire-request.json')
    proof = _read(folder / 'projection.json')
    if (sha256((folder / 'wire-request.json').read_bytes()).hexdigest() != intent['wire_file_sha256']
            or sha256((folder / 'projection.json').read_bytes()).hexdigest() != intent['projection_file_sha256']
            or project_request(request, policy=policy) != (wire, proof)):
        raise ValueError('native_recovery_projection_changed')


def validate_attempts(folder, fingerprint, *, completion=None, ledger=None):
    """Require a contiguous, complete attempt history; no interrupted reserve."""
    attempts = sorted(folder.glob('attempt-*'))
    if not 1 <= len(attempts) <= MAX_PREFLIGHT_ATTEMPTS:
        raise ValueError('native_recovery_attempts_invalid')
    for number, attempt in enumerate(attempts, 1):
        intent = _read(attempt / 'intent.json')
        if (attempt.name != f'attempt-{number:02d}' or intent.get('request_sha256') != fingerprint
                or intent.get('attempt') != number):
            raise ValueError('native_recovery_attempts_invalid')
        final = number == len(attempts)
        if final and completion is not None:
            done = _read(attempt / 'completed.json')
            if (set(p.name for p in attempt.iterdir()) != {'intent.json', 'completed.json'}
                    or done['completion_sha256'] != sha256(encoded(completion)).hexdigest()
                    or done.get('ledger') != ledger):
                raise ValueError('native_recovery_completion_changed')
        else:
            failure = _read(attempt / 'failed.json')
            if (set(p.name for p in attempt.iterdir()) != {'intent.json', 'failed.json'}
                    or failure.get('ledger') is not None
                    or failure.get('preflight_proof') != PREFLIGHT_FAILURE
                    or failure.get('automatic_retry') is not (number < MAX_PREFLIGHT_ATTEMPTS)):
                raise ValueError('native_recovery_not_preflight_only')
    if completion is None and len(attempts) != MAX_PREFLIGHT_ATTEMPTS:
        raise ValueError('native_recovery_interrupted_attempt')


def inspect_recovery_source(root):
    """Return the exact failed request and a digest inventory, without mutation."""
    root = Path(root)
    try:
        if root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
            raise ValueError()
        configuration = _read(root / 'transport.json')
        policy = input_policy(configuration)
        if (configuration.get('schema') != 2
                or configuration.get('max_preflight_attempts') != MAX_PREFLIGHT_ATTEMPTS
                or _read(root / 'blocked.json') != {'reason': 'model_call_failed_no_replay', 'automatic_replay': False}):
            raise ValueError()
        failed, completed = [], 0
        for folder in root.glob('call-*'):
            fingerprint = folder.name.removeprefix('call-')
            intent, request = _read(folder / 'intent.json'), _read(folder / 'request.json')
            if (intent['request_sha256'] != fingerprint
                    or sha256((folder / 'request.json').read_bytes()).hexdigest() != intent['request_file_sha256']
                    or sha256(encoded(request)).hexdigest() != fingerprint):
                raise ValueError()
            if (intent.get('automatic_retry') != 'proven_preflight_only'
                    or intent.get('max_preflight_attempts') != MAX_PREFLIGHT_ATTEMPTS):
                raise ValueError()
            validate_projection(folder, intent, request, policy=policy)
            if (folder / 'response.json').exists():
                reply = _read(folder / 'response.json')
                if (folder / 'failed.json').exists() or reply['sha256'] != sha256(encoded(reply['completion'])).hexdigest():
                    raise ValueError()
                validate_attempts(folder, fingerprint, completion=reply['completion'], ledger=reply['ledger'])
                completed += 1
            else:
                failure = _read(folder / 'failed.json')
                if (failure.get('code') != 'model_network_failed' or failure.get('ledger') is not None
                        or failure.get('preflight_proof') != PREFLIGHT_FAILURE
                        or failure.get('automatic_retry') is not False):
                    raise ValueError()
                validate_attempts(folder, fingerprint)
                failed.append((fingerprint, request))
        if len(failed) != 1:
            raise ValueError()
        files = {}
        for path in sorted(root.rglob('*')):
            if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                raise ValueError()
            if path.is_file():
                files[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
        return {'request_sha256': failed[0][0], 'request': failed[0][1],
                'completed_calls': completed, 'production': configuration['production'], 'files': files}
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError('native_recovery_source_not_proven_preflight') from None
