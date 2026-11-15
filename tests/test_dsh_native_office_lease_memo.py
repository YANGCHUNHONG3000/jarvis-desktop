"""Real OS locks must remain live checks after read-only proof memoization.

Only fixture-owned temporary leases are acquired. These tests execute no model,
Office worker, real task, repair, or replay.
"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import subprocess
import sys

import pytest

from agent_service.computer import ComputerError
from agent_service import dsh_native_verification as verification
from agent_service.run_lifecycle import assert_inactive, own_run
from test_run_lifecycle import context as run_context
from test_dsh_office import ctx as office_context


_LOCK_EXISTING = r'''
import sys
from pathlib import Path
from agent_service.run_lifecycle import _lock, _unlock
with Path(sys.argv[1]).open('r+b', buffering=0) as stream:
    _lock(stream)
    try:
        print('EXISTING_LEASE_LOCKED', flush=True)
        sys.stdin.readline()
    finally:
        _unlock(stream)
'''


@contextmanager
def locked_existing(path):
    """Hold byte zero in another process without rewriting any lease bytes."""
    process = subprocess.Popen([sys.executable, '-B', '-c', _LOCK_EXISTING, str(path)],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        ready = process.stdout.readline().strip()
        if ready != 'EXISTING_LEASE_LOCKED':
            _, errors = process.communicate(timeout=10)
            pytest.fail('Temporary lease process failed: ' + errors)
        yield
    finally:
        if process.poll() is None:
            _, errors = process.communicate('release\n', timeout=10)
            assert process.returncode == 0, errors
        else:
            process.communicate(timeout=10)


def fingerprints(root):
    return {path.relative_to(root).as_posix():
        (sha256(path.read_bytes()).hexdigest(), path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob('*') if path.is_file()}


@pytest.mark.parametrize('boundary', ['cache_hit', 'ancestor_hit', 'transaction_exit'])
def test_real_run_lease_change_rejects_provisional_cached_proof(run_context, boundary):
    session, plan, run = run_context
    with own_run(session, plan):
        pass
    before = fingerprints(session.root)
    calls = []

    def original():
        calls.append('original')
        verification.guard_predicate('lease-test-inactive', str(run),
                                     lambda: assert_inactive(run))
        return {'proven_inactive': True}

    def leaf():
        return verification.verified_call('lease-test-leaf', str(run), original,
                                          roots=(run,), files=(run.with_suffix('.json'),))

    def ancestor():
        return verification.verified_call('lease-test-ancestor', str(run), leaf)

    locker = None
    try:
        with pytest.raises(ComputerError, match='^run_owner_active$'):
            with verification.verification_transaction() as transaction:
                assert ancestor() == {'proven_inactive': True}
                assert calls == ['original']
                assert transaction.stats['predicates'] == 1
                locker = locked_existing(run / 'owner.lease')
                locker.__enter__()
                if boundary == 'cache_hit':
                    leaf()
                elif boundary == 'ancestor_hit':
                    ancestor()
                # The third case intentionally holds the other process's lock
                # through the transaction's final validation.
    finally:
        if locker is not None:
            locker.__exit__(None, None, None)
    assert calls == ['original']
    assert assert_inactive(run)['plan_sha256'] == plan['sha256']
    assert fingerprints(session.root) == before


def test_office_session_inspect_rechecks_own_lease_even_when_scan_is_cached(office_context, monkeypatch):
    session, _, _, executed = office_context
    root = session.root.parent
    before = fingerprints(root)
    original = session._scan_uncached
    scans = []

    def scan(requests):
        scans.append('scan')
        return original(requests)

    monkeypatch.setattr(session, '_scan_uncached', scan)
    locker = None
    try:
        with pytest.raises(ComputerError, match='^run_owner_active$'):
            with verification.verification_transaction() as transaction:
                first = session.inspect()
                assert session.inspect() == first
                assert scans == ['scan']
                assert transaction.stats['hits'] >= 1
                locker = locked_existing(session.root / 'lease')
                locker.__enter__()
                session.inspect()
    finally:
        if locker is not None:
            locker.__exit__(None, None, None)
    assert scans == ['scan']
    assert executed == []
    assert fingerprints(root) == before
