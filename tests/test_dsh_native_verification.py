"""Read-only graph caching must fail closed on evidence or ledger changes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3

import pytest

from agent_service.dsh_native_verification import (
    guard_file, guard_sqlite, guard_tree, verification_transaction, verified_call,
)


def test_graph_visits_once_and_returns_isolated_results(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'receipt.json').write_bytes(b'{"settled":true}')
    visits = []

    def leaf():
        visits.append('leaf')
        return {'artifacts': [{'path': str(source)}]}

    def parent():
        visits.append('parent')
        return verified_call('leaf', source, leaf, roots=(source,))

    with verification_transaction() as transaction:
        first = verified_call('parent', {'scope': None}, parent, roots=(source,))
        first['artifacts'].clear()
        second = verified_call('parent', {'scope': None}, parent, roots=(source,))
        assert second['artifacts']
        verified_call('leaf', source, leaf, roots=(source,))
        assert visits == ['parent', 'leaf']
        assert transaction.stats['hits'] == 2
        assert transaction.stats['paths'] == 2
    assert not transaction.cache and not transaction.paths
    with verification_transaction():
        verified_call('leaf', source, leaf, roots=(source,))
    assert visits == ['parent', 'leaf', 'leaf']


@pytest.mark.parametrize('keys', [(True, 1), (1, 1.0), ('x', Path('x')), ([1], (1,)),
                                   ({'live': False}, {'live': 0})])
def test_keys_are_type_exact(keys):
    calls = []
    with verification_transaction():
        for key in keys:
            verified_call('proof', key, lambda: calls.append(key))
    assert len(calls) == 2


def test_errors_are_not_cached_and_nested_operation_shares_scope():
    calls = []

    def unreliable():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError('original_failure')
        return 'proven'

    with verification_transaction() as outer:
        with pytest.raises(ValueError, match='original_failure'):
            verified_call('proof', None, unreliable)
        with verification_transaction() as inner:
            assert inner is outer
            assert verified_call('proof', None, unreliable) == 'proven'
        assert verified_call('proof', None, unreliable) == 'proven'
    assert len(calls) == 2


def test_cycles_and_bounds_do_not_bypass_original_checks(tmp_path):
    with verification_transaction():
        with pytest.raises(ValueError, match='verification_cycle'):
            verified_call('proof', 'same', lambda: verified_call('proof', 'same', lambda: None))
    with verification_transaction(max_nodes=1):
        verified_call('proof', 1, lambda: None)
        with pytest.raises(ValueError, match='verification_limit'):
            verified_call('proof', 2, lambda: None)
    (tmp_path / 'large').write_bytes(b'123')
    with verification_transaction(max_bytes=2):
        with pytest.raises(ValueError, match='verification_limit'):
            guard_file(tmp_path / 'large')
    with verification_transaction(max_paths=1):
        with pytest.raises(ValueError, match='verification_limit'):
            guard_tree(tmp_path)


@pytest.mark.parametrize('mutation', ['bytes', 'newfile', 'remove', 'replace', 'metadata'])
def test_outer_exit_revalidates_exact_tree(tmp_path, mutation):
    receipt = tmp_path / 'receipt'
    receipt.write_bytes(b'paid')
    original = receipt.stat()
    with pytest.raises(ValueError, match='verification_(changed|file_missing)'):
        with verification_transaction():
            assert verified_call('proof', tmp_path, lambda: 'settled', roots=(tmp_path,)) == 'settled'
            if mutation == 'bytes':
                receipt.write_bytes(b'FAKE')
                os.utime(receipt, ns=(original.st_atime_ns, original.st_mtime_ns))
            elif mutation == 'newfile':
                (tmp_path / 'pending.json').write_bytes(b'unknown')
            elif mutation == 'remove':
                receipt.unlink()
            elif mutation == 'replace':
                receipt.unlink()
                receipt.write_bytes(b'paid')
                os.utime(receipt, ns=(original.st_atime_ns, original.st_mtime_ns))
            else:
                os.utime(receipt, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000))
            # A hit stays provisional until the operation closes.
            assert verified_call('proof', tmp_path, lambda: 'wrong', roots=(tmp_path,)) == 'settled'


def test_absent_claim_is_guarded(tmp_path):
    claim = tmp_path / 'claim.json'
    with pytest.raises(ValueError, match='verification_changed'):
        with verification_transaction():
            guard_file(claim, missing_ok=True)
            claim.write_bytes(b'{"claimed":true}')


def test_link_aliases_are_rejected(tmp_path):
    source = tmp_path / 'source'
    source.write_bytes(b'proof')
    hardlink = tmp_path / 'hardlink'
    os.link(source, hardlink)
    with verification_transaction():
        with pytest.raises(ValueError, match='verification_link_rejected'):
            guard_file(hardlink)
    hardlink.unlink()
    alias = tmp_path / 'alias'
    try:
        alias.symlink_to(source)
    except OSError:
        return  # Windows may deny symlink creation; hardlink check above ran.
    with verification_transaction():
        with pytest.raises(ValueError, match='verification_link_rejected'):
            guard_file(alias)


@pytest.mark.parametrize('journal', ['DELETE', 'WAL'])
@pytest.mark.parametrize('change', ['pending', 'receipt', 'fault'])
def test_independent_sqlite_commits_invalidate_proof(tmp_path, journal, change):
    path = tmp_path / 'ledger.sqlite3'
    writer = sqlite3.connect(path)
    writer.execute('PRAGMA journal_mode=' + journal)
    writer.execute('CREATE TABLE reservations (id INTEGER, state TEXT, charge INTEGER)')
    writer.execute('CREATE TABLE faults (reason TEXT)')
    writer.execute("INSERT INTO reservations VALUES (1, 'settled', 7)")
    writer.commit()
    try:
        with pytest.raises(ValueError, match='verification_ledger_changed'):
            with verification_transaction():
                guard_sqlite(path)
                verified_call('ledger_proof', 1, lambda: {'charge': 7})
                if change == 'pending':
                    writer.execute("INSERT INTO reservations VALUES (2, 'pending', NULL)")
                elif change == 'receipt':
                    writer.execute('UPDATE reservations SET charge = 8 WHERE id = 1')
                else:
                    writer.execute("INSERT INTO faults VALUES ('accounting_fault')")
                writer.commit()
                assert verified_call('ledger_proof', 1, lambda: 'stale') == {'charge': 7}
    finally:
        writer.close()


def test_readonly_sqlite_proof_does_not_change_evidence(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    with sqlite3.connect(path) as writer:
        writer.execute('CREATE TABLE receipt (id INTEGER)')
        writer.execute('INSERT INTO receipt VALUES (1)')
    before = path.read_bytes()
    with verification_transaction():
        guard_sqlite(path)
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as reader:
            assert reader.execute('SELECT id FROM receipt').fetchone() == (1,)
    assert path.read_bytes() == before


def test_live_and_unscoped_calls_are_never_cached():
    calls = []

    def call():
        calls.append(1)
        return len(calls)

    assert verified_call('proof', None, call) == 1
    assert verified_call('proof', None, call) == 2
    with verification_transaction():
        for _ in range(2):
            verified_call('outer', None, lambda: verified_call('inner', None, call), live=True)
    assert len(calls) == 4


def test_thread_and_async_child_do_not_inherit_parent_cache():
    calls = []

    def call():
        calls.append(1)
        return len(calls)

    async def run():
        with verification_transaction():
            assert verified_call('proof', None, call) == 1

            async def child():
                with verification_transaction():
                    assert verified_call('proof', None, call) == 2
                    assert verified_call('proof', None, call) == 2

            await asyncio.create_task(child())
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(verified_call, 'proof', None, call).result() == 3
            assert verified_call('proof', None, call) == 1

    asyncio.run(run())
    assert len(calls) == 3


def test_exception_cleanup_does_not_leave_stale_transaction(tmp_path):
    source = tmp_path / 'receipt'
    source.write_bytes(b'old')
    with pytest.raises(RuntimeError):
        with verification_transaction():
            verified_call('proof', source, source.read_bytes, files=(source,))
            raise RuntimeError('cancelled')
    source.write_bytes(b'new')
    with verification_transaction():
        assert verified_call('proof', source, source.read_bytes, files=(source,)) == b'new'
