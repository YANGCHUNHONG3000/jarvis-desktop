"""Proof reuse cannot turn an unchanged file into a cached live lease."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_service.dsh_native_verification import (
    guard_predicate, guard_file, verification_transaction, verified_call,
)
from agent_service.dsh_office import OfficeSession


def test_predicate_runs_now_hit_and_exit():
    calls = []
    def check():
        calls.append('check')
    def proof():
        guard_predicate('lease', 'run', check)
        return {'ok': True}
    with verification_transaction() as tx:
        assert verified_call('leaf', 1, proof) == verified_call('leaf', 1, proof)
        assert len(calls) == 2
    assert len(calls) == 4 and tx.predicates == {} and tx.frames == []


@pytest.mark.parametrize('where', ['leaf', 'ancestor', 'exit'])
def test_lease_acquired_without_changing_bytes_is_not_reused(where):
    state = {'active': False}
    def check():
        if state['active']:
            raise ValueError('run_owner_active')
    def leaf():
        guard_predicate('lease', 'run', check)
        return 'verified'
    def parent():
        return verified_call('leaf', 1, leaf)
    with pytest.raises(ValueError, match='run_owner_active'):
        with verification_transaction():
            assert verified_call('parent', 1, parent) == 'verified'
            state['active'] = True
            if where == 'leaf':
                verified_call('leaf', 1, leaf)
            elif where == 'ancestor':
                verified_call('parent', 1, parent)


def test_hit_propagates_predicate_to_new_ancestor():
    state = {'active': False}
    def check():
        if state['active']:
            raise ValueError('active')
    def leaf():
        guard_predicate('lease', 'run', check)
        return True
    with pytest.raises(ValueError, match='active'):
        with verification_transaction():
            verified_call('leaf', 1, leaf)
            verified_call('new-parent', 1, lambda: verified_call('leaf', 1, leaf))
            state['active'] = True
            verified_call('new-parent', 1, lambda: None)


def test_unrelated_byte_hit_does_not_reprobe_lease(tmp_path):
    file = tmp_path / 'data'
    file.write_bytes(b'unchanged')
    calls = []
    def check():
        calls.append(True)
    def leaf():
        guard_predicate('lease', 'run', check)
        return True
    with verification_transaction():
        verified_call('leaf', 1, leaf)
        verified_call('bytes', str(file), file.read_bytes, files=(file,))
        before = len(calls)
        verified_call('bytes', str(file), file.read_bytes, files=(file,))
        assert len(calls) == before


def test_same_id_cannot_replace_checker():
    with pytest.raises(ValueError, match='predicate_changed'):
        with verification_transaction():
            guard_predicate('lease', 'run', lambda: None)
            guard_predicate('lease', 'run', lambda: True)


def test_checker_code_changed_after_registration_is_rejected():
    def check():
        return None
    def changed():
        return True
    with pytest.raises(ValueError, match='predicate_changed'):
        with verification_transaction():
            guard_predicate('lease', 'run', check)
            check.__code__ = changed.__code__


def test_false_probe_rejects_and_outside_transaction_does_not_add_gates():
    guard_predicate('x', 1, lambda: False)
    with pytest.raises(ValueError, match='predicate_failed'):
        with verification_transaction():
            guard_predicate('x', 1, lambda: False)


class Proof(OfficeSession):
    def __init__(self, root):
        self.root, self.reopened, self.contract = root, True, 'test'
        (root / 'lease').write_bytes(b'lease')
        self.scans = self.leases = 0
        self.blocked, self.active = False, False
    def _configuration(self):
        return {'contract': self.contract}
    @contextmanager
    def _own(self):
        self.leases += 1
        if self.active:
            raise ValueError('session_in_use')
        yield
    def _requests(self):
        return []
    def _scan_uncached(self, requests):
        self.scans += 1
        return {'completed': [], 'refs': [], 'records': []}, [], self.blocked


def register_fixture(monkeypatch, path, *, closed=True):
    from agent_service import dsh_native_office_dependencies
    def register(session):
        guard_file(path)
        return ('closed',) if closed else None
    monkeypatch.setattr(dsh_native_office_dependencies, 'register_dependencies', register)


def test_inspect_repeats_session_lease_but_reuses_scan(tmp_path, monkeypatch):
    file = tmp_path / 'proof'
    file.write_bytes(b'proof')
    register_fixture(monkeypatch, file)
    session = Proof(tmp_path)
    with verification_transaction():
        first = verified_call('ancestor', 1, session.inspect)
        second = verified_call('ancestor', 1, session.inspect)
        assert first == second and session.leases == 2 and session.scans == 1


def test_session_lease_acquired_after_scan_never_skipped(tmp_path, monkeypatch):
    file = tmp_path / 'proof'
    file.write_bytes(b'proof')
    register_fixture(monkeypatch, file)
    session = Proof(tmp_path)
    with verification_transaction():
        verified_call('ancestor', 1, session.inspect)
        session.active = True
        with pytest.raises(ValueError, match='session_in_use'):
            verified_call('ancestor', 1, session.inspect)
        assert session.scans == 1 and session.leases == 2


@pytest.mark.parametrize('prefix', [None, set()])
def test_prefix_none_and_empty_have_distinct_scan_keys(tmp_path, monkeypatch, prefix):
    file = tmp_path / 'proof'
    file.write_bytes(b'proof')
    register_fixture(monkeypatch, file)
    session = Proof(tmp_path)
    with verification_transaction():
        session.prefix = prefix
        session.inspect()
        session.prefix = set() if prefix is None else None
        session.inspect()
        assert session.scans == 2


@pytest.mark.parametrize('mode', ['unsupported', 'blocked'])
def test_unsupported_or_unknown_scan_never_memoized(tmp_path, monkeypatch, mode):
    file = tmp_path / 'proof'
    file.write_bytes(b'proof')
    register_fixture(monkeypatch, file, closed=mode != 'unsupported')
    session = Proof(tmp_path)
    session.blocked = mode == 'blocked'
    with verification_transaction():
        session.inspect()
        session.inspect()
        assert session.scans == 2


def test_live_scan_does_not_collect_or_memoize(tmp_path, monkeypatch):
    from agent_service import dsh_native_office_dependencies
    monkeypatch.setattr(dsh_native_office_dependencies, 'register_dependencies',
                        lambda session: pytest.fail('live collector must not run'))
    session = Proof(tmp_path)
    session.inspect()
    session.inspect()
    assert session.scans == 2 and session.leases == 2
