"""Offline integration checks for cached native evidence dependencies."""
import sqlite3

import pytest

from agent_service import dsh_native_capture_source as capture
from agent_service import dsh_native_resume as resume
from agent_service import dsh_native_tasks as tasks
from agent_service import dsh_native_verification as verification


def test_capture_bundle_directory_change_invalidates_cached_source(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    manifest = bundle / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    (bundle / 'captures.json').write_text('{}', encoding='utf-8')
    calls = []

    def inspect(path):
        calls.append(path)
        assert {p.name for p in bundle.iterdir()} == {'manifest.json', 'captures.json'}
        return {'artifacts': []}

    monkeypatch.setattr(capture, 'inspect_capture_bundle', inspect)
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            assert tasks._source_outputs(manifest, 'verified_capture') == []
            (bundle / 'unexpected.json').write_text('{}', encoding='utf-8')
            assert tasks._source_outputs(manifest, 'verified_capture') == []
            assert len(calls) == 1


def test_capture_inventory_tracks_directory_additions(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'receipt.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            assert list(capture._inventory(source)) == ['receipt.json']
            (source / 'new-receipt.json').write_text('{}', encoding='utf-8')


def test_resume_external_claim_stays_guarded_after_cache_hit(tmp_path):
    claim = tmp_path / 'external-claim.json'
    claim.write_bytes(b'{"child":"first"}')
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            check = lambda: verification.verified_call('resume-proof', 'source', lambda: resume._file(claim))
            old = check()
            claim.write_bytes(b'{"child":"other"}')
            assert check() == old


def test_prepared_task_inspects_without_creating_or_requiring_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / 'absent-ledger.sqlite3'
    monkeypatch.setattr(tasks, 'DEFAULT_LEDGER', ledger)
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    prepared = store.prepare('Write a short report.')
    assert store.inspect(prepared['id'])['status'] == 'prepared'
    assert not ledger.exists()


def test_inspect_tracks_absent_terminal(tmp_path):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    prepared = store.prepare('Write a short report.')
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            assert store.inspect(prepared['id'])['status'] == 'prepared'
            (store._folder(prepared['id']) / 'terminal.json').write_text('{}', encoding='utf-8')


def test_inspect_exit_validation_failure_clears_all_authority(tmp_path, monkeypatch):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    prepared = store.prepare('Write a short report.')
    original = verification._Transaction.validate

    def validate(transaction):
        original(transaction)
        raise ValueError('native_task_verification_changed')

    monkeypatch.setattr(verification._Transaction, 'validate', validate)
    result = store.inspect(prepared['id'])
    assert result['status'] == 'validation_failed'
    assert result['error'] == 'native_task_verification_changed'
    assert result['artifacts'] == result['partial_artifacts'] == []
    assert result['partial_verified'] is result['resume_available'] is False


@pytest.mark.parametrize('kind', ['missing', 'directory', 'oversize'])
def test_bytes_preserves_original_file_errors_before_hashing(tmp_path, monkeypatch, kind):
    source = tmp_path / 'source'
    if kind == 'directory':
        source.mkdir()
    elif kind == 'oversize':
        with source.open('wb') as stream:
            stream.truncate(32 * 1024 * 1024 + 1)

    def unexpected(*args, **kwargs):
        pytest.fail('Invalid input must fail before dependency hashing')

    monkeypatch.setattr(tasks, 'verified_call', unexpected)
    with verification.verification_transaction():
        with pytest.raises(ValueError, match='^native_task_file_invalid$'):
            tasks._bytes(source)


def test_uncached_office_dependency_propagates_through_all_ancestors(tmp_path):
    source = tmp_path / 'known-source'
    source.write_bytes(b'original')
    calls = []

    def office_proof():
        verification.uncached_dependency()
        calls.append('office')
        return tasks._bytes(source)

    def source_proof():
        calls.append('source')
        return verification.verified_call('office', None, office_proof)

    with verification.verification_transaction() as transaction:
        for _ in range(2):
            result = verification.verified_call('submission', None, lambda:
                verification.verified_call('source', None, source_proof))
            assert result == b'original'
        assert calls == ['source', 'office', 'source', 'office']
        assert transaction.stats['hits'] == 1  # Fully guarded file bytes still deduplicate.


def test_live_dependency_prevents_ancestor_cache_hit():
    calls = []

    def live():
        calls.append(1)
        return len(calls)

    with verification.verification_transaction():
        for expected in (1, 2):
            assert verification.verified_call('parent', None, lambda:
                verification.verified_call('live', None, live, live=True)) == expected


def test_uncached_dependency_keeps_final_byte_guards(tmp_path):
    source = tmp_path / 'receipt'
    source.write_bytes(b'original')
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            tasks._bytes(source)
            verification.uncached_dependency()
            source.write_bytes(b'changed')


def _closed_wal_database(path):
    writer = sqlite3.connect(path)
    try:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE receipt (id INTEGER)')
        writer.execute('INSERT INTO receipt VALUES (1)')
        writer.commit()
    finally:
        writer.close()


def test_closed_wal_guard_does_not_create_sidecars(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    _closed_wal_database(path)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    assert set(before) == {path.name}
    with verification.verification_transaction() as transaction:
        verification.guard_sqlite(path)
        connection, _ = transaction.databases[path]
        assert connection.execute('SELECT id FROM receipt').fetchall() == [(1,)]
        assert {p.name for p in tmp_path.iterdir()} == set(before)
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


def test_closed_wal_guard_detects_new_external_commit(tmp_path):
    path = tmp_path / 'ledger.sqlite3'
    _closed_wal_database(path)
    writer = None
    try:
        with pytest.raises(ValueError, match='verification_changed'):
            with verification.verification_transaction():
                verification.guard_sqlite(path)
                writer = sqlite3.connect(path)
                writer.execute('INSERT INTO receipt VALUES (2)')
                writer.commit()
    finally:
        if writer is not None:
            writer.close()


@pytest.mark.parametrize('suffix', ['-wal', '-shm'])
def test_incomplete_wal_pair_is_rejected_without_creating_peer(tmp_path, suffix):
    path = tmp_path / 'ledger.sqlite3'
    _closed_wal_database(path)
    path.with_name(path.name + suffix).write_bytes(b'orphan')
    before = {p.name for p in tmp_path.iterdir()}
    with verification.verification_transaction():
        with pytest.raises(ValueError, match='verification_sqlite_sidecars_incomplete'):
            verification.guard_sqlite(path)
    assert {p.name for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize('kind', ['office_scope', 'unified_scope', 'capability_scope'])
def test_prepared_office_submission_cannot_cache_its_external_validator(tmp_path, monkeypatch, kind):
    store = tasks.NativeTaskStore(tmp_path / 'tasks')
    task_id = 'a' * 32
    calls = []
    record = {'id': task_id, kind: {'approved': True}}
    # Stop after the scope marker, at the first subsequent dependency access.
    # The exception itself is converted by a surrounding proof node, exercising
    # propagation even when an ancestor would otherwise cache that outcome.
    def read(path):
        calls.append(path)
        return dict(record)

    monkeypatch.setattr(tasks, '_json', read)
    def inspect_submission():
        try:
            store._submission_uncached(task_id)
        except ValueError as exc:
            assert str(exc) == 'native_task_submission_changed'
            return 'remaining fixture deliberately absent'
        pytest.fail('Fixture must stop before any live validation')

    with verification.verification_transaction():
        for _ in range(2):
            assert verification.verified_call('submission-parent', task_id, inspect_submission)
    assert len(calls) == 2


@pytest.mark.parametrize('kind', ['document.docx', 'agent-desktop.exe'])
def test_agent_desktop_external_bytes_guard_survives_ancestor_cache_hit(tmp_path, kind):
    from agent_service import dsh_native_agent_desktop as desktop
    path = tmp_path / kind
    path.write_bytes(b'original')
    calls = []
    def inspect():
        calls.append(True)
        return desktop._file(path)
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            before = verification.verified_call('agent-ancestor', kind, inspect)
            path.write_bytes(b'modified')
            assert verification.verified_call('agent-ancestor', kind, inspect) == before
            assert calls == [True]


def test_agent_desktop_external_json_claim_is_guarded(tmp_path):
    from agent_service import dsh_native_agent_desktop as desktop
    path = tmp_path / 'claim.json'
    path.write_text('{"child":"first"}', encoding='utf-8')
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction():
            assert desktop._json(path) == {'child': 'first'}
            path.write_text('{"child":"other"}', encoding='utf-8')
