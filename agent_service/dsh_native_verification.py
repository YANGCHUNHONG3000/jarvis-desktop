"""Operation-local deduplication for closed, read-only native evidence graphs.

The caller must leave the transaction before any write, claim, live observation
or execution. A cached proof is provisional until the outer context has checked
all guarded bytes again. Nothing is retained between operations.
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256
from functools import partial
import math
import os
from pathlib import Path
import sqlite3
import stat
import threading
from types import FunctionType


_ACTIVE = ContextVar('native_readonly_verification', default=None)


def _owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return os.getpid(), threading.get_ident(), task


def _current():
    transaction = _ACTIVE.get()
    return transaction if transaction is not None and transaction.owner == _owner() else None


def _typed(value):
    """Keep keys type-exact; callers explicitly supply all proof-affecting args."""
    kind = type(value)
    if value is None or kind in (str, bytes, bool, int):
        return kind.__name__, value
    if kind is float and math.isfinite(value):
        return 'float', value.hex()
    if isinstance(value, Path):
        return 'path', str(value)
    if kind in (tuple, list):
        return kind.__name__, tuple(_typed(item) for item in value)
    if kind is dict:
        pairs = [(_typed(key), _typed(item)) for key, item in value.items()]
        return 'dict', tuple(sorted(pairs, key=repr))
    raise ValueError('native_task_verification_key_invalid')


def _physical(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise ValueError('native_task_verification_link_rejected')
    if path.resolve() != path:
        raise ValueError('native_task_verification_path_invalid')
    return path


def _predicate_signature(operation):
    """Reject reusing a predicate ID for a different checker or captured path."""
    def capture(value):
        if value is None or type(value) in (str, bytes, bool, int, float) or isinstance(value, Path):
            return _typed(value)
        # Mutable probe state must retain its identity, not its changing value.
        return type(value), id(value)
    if isinstance(operation, partial):
        return ('partial', _predicate_signature(operation.func),
                tuple(capture(v) for v in operation.args),
                tuple(sorted((k, capture(v)) for k, v in (operation.keywords or {}).items())))
    if not isinstance(operation, FunctionType):
        raise ValueError('native_task_verification_predicate_invalid')
    return (operation.__code__, tuple(capture(v) for v in operation.__defaults__ or ()),
            tuple(sorted((k, capture(v)) for k, v in (operation.__kwdefaults__ or {}).items())),
            tuple(capture(cell.cell_contents) for cell in operation.__closure__ or ()),
            tuple((name, id(operation.__globals__[name])) for name in operation.__code__.co_names
                  if name in operation.__globals__ and callable(operation.__globals__[name])))


def _signature(info):
    return (info.st_mode, info.st_dev, info.st_ino, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class _Transaction:
    def __init__(self, max_nodes, max_paths, max_bytes):
        self.owner = _owner()
        self.max_nodes, self.max_paths, self.max_bytes = max_nodes, max_paths, max_bytes
        self.cache, self.visiting, self.paths, self.databases = {}, set(), {}, {}
        self.sqlite_sidecars = {}
        self.predicates, self.node_predicates, self.frames = {}, {}, []
        self.probing = False
        self.uncached_generation = 0
        self.expanded = set()
        self.stats = {'hits': 0, 'nodes': 0, 'paths': 0, 'hashed_bytes': 0}
        self.stats.update(predicates=0, predicate_checks=0)

    def probe(self, identities):
        if self.probing:
            raise ValueError('native_task_verification_predicate_invalid')
        self.probing = True
        try:
            for identity in sorted(identities, key=repr):
                signature, operation = self.predicates[identity]
                if signature != _predicate_signature(operation):
                    raise ValueError('native_task_verification_predicate_changed')
                self.stats['predicate_checks'] += 1
                if operation() is False:
                    raise ValueError('native_task_verification_predicate_failed')
        finally:
            self.probing = False

    def inherit(self, identities):
        for frame in self.frames:
            frame.update(identities)

    def snapshot(self, path, missing_ok=False, *, final=False):
        path = _physical(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return ('missing',)
            raise ValueError('native_task_verification_file_missing') from None
        signature = _signature(info)
        if stat.S_ISDIR(info.st_mode):
            names = tuple(sorted(item.name for item in path.iterdir()))
            result = ('directory', signature, names)
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                raise ValueError('native_task_verification_link_rejected')
            if not final:
                self.stats['hashed_bytes'] += info.st_size
                if self.stats['hashed_bytes'] > self.max_bytes:
                    raise ValueError('native_task_verification_limit')
            digest = sha256()
            with path.open('rb') as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
            result = ('file', signature, digest.hexdigest())
        else:
            raise ValueError('native_task_verification_file_invalid')
        if _signature(path.lstat()) != signature:
            raise ValueError('native_task_verification_changed')
        return result

    def guard(self, path, missing_ok=False):
        path = Path(path).absolute()
        if path not in self.paths:
            if len(self.paths) + len(self.sqlite_sidecars) >= self.max_paths:
                raise ValueError('native_task_verification_limit')
            self.paths[path] = self.snapshot(path, missing_ok)
            self.stats['paths'] = len(self.paths) + len(self.sqlite_sidecars)
        return path, self.paths[path]

    def tree(self, root):
        root, initial = self.guard(root)
        if initial[0] != 'directory':
            raise ValueError('native_task_verification_directory_required')
        pending = [root]
        while pending:
            path = pending.pop()
            _, value = self.guard(path)
            if value[0] == 'directory' and path not in self.expanded:
                for name in value[2]:
                    child = path / name
                    _, child_value = self.guard(child)
                    if child_value[0] == 'directory':
                        pending.append(child)
                self.expanded.add(path)

    def sqlite(self, path):
        path, value = self.guard(path)
        if value[0] != 'file':
            raise ValueError('native_task_verification_file_invalid')
        if path not in self.databases:
            wal, shm = (Path(str(path) + suffix) for suffix in ('-wal', '-shm'))
            for sidecar in (wal, shm):
                _physical(sidecar)
            wal_exists, shm_exists = wal.exists(), shm.exists()
            if wal_exists != shm_exists:
                # An orphan WAL may still contain committed rows. Never hide it
                # by opening only the main file, or create its missing peer.
                raise ValueError('native_task_verification_sqlite_sidecars_incomplete')
            with path.open('rb') as stream:
                header = stream.read(20)
            uri = path.as_uri() + '?mode=ro'
            if not wal_exists:
                self.guard(wal, missing_ok=True)
                self.guard(shm, missing_ok=True)
                if header[18:20] == b'\x02\x02':
                    # A checkpointed WAL database otherwise creates WAL/SHM
                    # even in mode=ro. Main bytes and absent sidecars are guarded.
                    uri += '&immutable=1'
            else:
                self.guard(wal)
                if len(self.paths) + len(self.sqlite_sidecars) >= self.max_paths:
                    raise ValueError('native_task_verification_limit')
                self.sqlite_sidecars[shm] = self._sidecar_identity(shm)
                self.stats['paths'] = len(self.paths) + len(self.sqlite_sidecars)
            connection = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                version = connection.execute('PRAGMA data_version').fetchone()[0]
            except BaseException:
                connection.close()
                raise
            self.databases[path] = connection, version

    @staticmethod
    def _sidecar_identity(path):
        info = _physical(path).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('native_task_verification_link_rejected')
        # Readers may change SHM read marks. Its identity must remain fixed;
        # committed changes are caught by data_version and the guarded WAL.
        return info.st_mode, info.st_dev, info.st_ino, info.st_nlink

    def validate(self):
        self.probe(self.predicates)
        # The same open readonly connection sees commits by independent writers,
        # including commits confined to WAL with an unchanged main database.
        for connection, version in self.databases.values():
            if connection.execute('PRAGMA data_version').fetchone()[0] != version:
                raise ValueError('native_task_verification_ledger_changed')

        for path, expected in self.paths.items():
            if self.snapshot(path, missing_ok=expected[0] == 'missing', final=True) != expected:
                raise ValueError('native_task_verification_changed')
        for path, expected in self.sqlite_sidecars.items():
            if self._sidecar_identity(path) != expected:
                raise ValueError('native_task_verification_ledger_changed')
        # Check once more after byte validation rather than only before it.
        for connection, version in self.databases.values():
            if connection.execute('PRAGMA data_version').fetchone()[0] != version:
                raise ValueError('native_task_verification_ledger_changed')
        self.probe(self.predicates)

    def close(self):
        for connection, _ in self.databases.values():
            connection.close()
        self.cache.clear()
        self.visiting.clear()
        self.expanded.clear()
        self.paths.clear()
        self.databases.clear()
        self.sqlite_sidecars.clear()
        self.predicates.clear()
        self.node_predicates.clear()
        self.frames.clear()


@contextmanager
def verification_transaction(*, max_nodes=256, max_paths=10000, max_bytes=256 * 1024 * 1024):
    """Join a readonly operation, validating all evidence at its outer exit."""
    for limit in (max_nodes, max_paths, max_bytes):
        if type(limit) is not int or limit < 1:
            raise ValueError('native_task_verification_limit_invalid')
    existing = _current()
    if existing is not None:
        yield existing
        return
    transaction = _Transaction(max_nodes, max_paths, max_bytes)
    token = _ACTIVE.set(transaction)
    try:
        yield transaction
        transaction.validate()
    finally:
        try:
            transaction.close()
        finally:
            _ACTIVE.reset(token)


def guard_file(path, *, missing_ok=False):
    """Track an exact file, or an explicitly permitted absent claim/marker."""
    transaction = _current()
    if transaction is not None:
        _, value = transaction.guard(path, missing_ok)
        if value[0] not in ('file', 'missing'):
            raise ValueError('native_task_verification_file_invalid')


def guard_tree(root):
    """Track all bytes, metadata and directory membership under a closed root."""
    transaction = _current()
    if transaction is not None:
        transaction.tree(root)


def guard_sqlite(path):
    """Track database identity/bytes and external commits, without writing it."""
    transaction = _current()
    if transaction is not None:
        transaction.sqlite(path)


def uncached_dependency():
    """Keep this proof and all active ancestors uncached when dependencies are incomplete."""
    transaction = _current()
    if transaction is not None:
        transaction.uncached_generation += 1


def verification_active():
    return _current() is not None


def guard_predicate(namespace, key, operation):
    """Re-probe a volatile invariant now, on dependent hits and at outer exit.

    This is never a cached live observation. Call from the proof operation that
    first uses it; its dependency is propagated even through ancestor hits.
    """
    transaction = _current()
    if transaction is None:
        return
    if type(namespace) is not str or not namespace:
        raise ValueError('native_task_verification_predicate_invalid')
    identity = namespace, _typed(key)
    signature = _predicate_signature(operation)
    previous = transaction.predicates.get(identity)
    if previous is not None and previous[0] != signature:
        raise ValueError('native_task_verification_predicate_changed')
    if previous is None:
        if len(transaction.predicates) >= transaction.max_nodes:
            raise ValueError('native_task_verification_limit')
        transaction.predicates[identity] = signature, operation
        transaction.stats['predicates'] = len(transaction.predicates)
    transaction.probe((identity,))
    transaction.inherit((identity,))


def verified_call(namespace, key, operation, *, roots=(), files=(), sqlite=(), live=False):
    """Deduplicate one successful proof node with explicit complete dependencies.

    Outside a transaction and for live observations the original operation runs
    normally. ``files`` entries must exist; use ``guard_file(missing_ok=True)``
    inside an operation for optional claims. Exceptions never become cache hits.
    """
    transaction = _current()
    if transaction is None:
        return operation()
    if live is not False:
        uncached_dependency()
        token = _ACTIVE.set(None)
        try:
            return operation()
        finally:
            _ACTIVE.reset(token)
    if type(namespace) is not str or not namespace:
        raise ValueError('native_task_verification_key_invalid')
    roots, files, sqlite = tuple(roots), tuple(files), tuple(sqlite)
    identity = namespace, _typed(key), _typed((roots, files, sqlite))
    if identity in transaction.visiting:
        raise ValueError('native_task_verification_cycle')
    for root in roots:
        guard_tree(root)
    for path in files:
        guard_file(path)
    for path in sqlite:
        guard_sqlite(path)
    if identity in transaction.cache:
        predicates = transaction.node_predicates.get(identity, ())
        transaction.probe(predicates)
        transaction.inherit(predicates)
        transaction.stats['hits'] += 1
        return deepcopy(transaction.cache[identity])
    if transaction.stats['nodes'] >= transaction.max_nodes:
        raise ValueError('native_task_verification_limit')
    transaction.stats['nodes'] += 1
    transaction.visiting.add(identity)
    frame = set()
    transaction.frames.append(frame)
    generation = transaction.uncached_generation
    try:
        result = operation()
        if transaction.uncached_generation == generation:
            transaction.cache[identity] = deepcopy(result)
            transaction.node_predicates[identity] = frozenset(frame)
        return deepcopy(result)
    finally:
        transaction.frames.pop()
        transaction.visiting.remove(identity)
