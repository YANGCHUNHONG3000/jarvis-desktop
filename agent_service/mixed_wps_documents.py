"""Mixed-task WPS document proofs, using the existing native identity reader."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from .computer import ComputerError
from . import windows_visual_binding as native

_ACTIVE = ContextVar('mixed_wps_documents', default=None)


def require(ok, code='mixed_wps_document_evidence_changed'):
    if not ok:
        raise ComputerError(code)


def is_wps(window):
    from .windows_access import _kind
    return _kind(window) == 'wps'


def verify(rows, windows):
    require(type(rows) is list)
    expected = [w for w in windows if is_wps(w)]
    require(len(rows) == len(expected), 'mixed_wps_document_original_required')
    for row, window in zip(rows, expected):
        require(type(row) is dict and set(row) == {'window', 'document'} and row['window'] == window)
        native.verify(row['document'], window=window, allow_find=True)
    return rows


def _capture(backend, window, *, stop):
    reader = getattr(backend, 'mixed_document_identity', None) or backend.visual_document_identity
    return reader(window, stop=stop)


def capture(backend, windows, *, stop):
    rows = [{'window': deepcopy(w), 'document': _capture(backend, w, stop=stop)}
            for w in windows if is_wps(w)]
    return verify(rows, windows)


def recheck(rows, backend, *, stop):
    for row in rows:
        native.verify(row['document'], window=row['window'], allow_find=True)
        fresh = _capture(backend, row['window'], stop=stop)
        native.verify(fresh, window=row['window'], allow_find=True)
        require(native.same_document(row['document'], fresh), 'mixed_wps_document_changed')


def replacement(rows, old, new, backend, *, stop):
    if not is_wps(old):
        return None
    matches = [row['document'] for row in rows if row['window'] == old]
    require(len(matches) == 1, 'mixed_wps_document_original_required')
    original = native.verify(matches[0], window=old, allow_find=True)
    fresh = _capture(backend, new, stop=stop)
    verify_replacement({'old': original, 'new': fresh}, old, new)
    return {'old': deepcopy(original), 'new': fresh}


def verify_replacement(value, old, new):
    require(type(value) is dict and set(value) == {'old', 'new'})
    native.verify(value['old'], window=old, allow_find=True)
    native.verify(value['new'], window=new, allow_find=True)
    require(native.same_document(value['old'], value['new']), 'mixed_wps_document_changed')


def remap(rows, old, new, documents):
    result = deepcopy(rows)
    if is_wps(old):
        verify_replacement(documents, old, new)
        matches = [r for r in result if r['window'] == old]
        require(len(matches) == 1 and matches[0]['document'] == documents['old'])
        matches[0].update(window=deepcopy(new), document=deepcopy(documents['new']))
    return result


@contextmanager
def execution(rows):
    token = _ACTIVE.set(deepcopy(rows))
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def request_document(window):
    rows = _ACTIVE.get()
    if rows is None:
        return None
    require(type(window) is dict)
    if not is_wps(window):
        return None
    matches = [r['document'] for r in rows if r['window'] == window]
    require(len(matches) == 1, 'mixed_wps_document_original_required')
    return deepcopy(matches[0])


def native_preflight(document, window, check):
    native.verify(document, window=window, allow_find=True)
    fresh = native.capture(window, check, allow_find=True)
    require(native.same_document(document, fresh), 'mixed_wps_document_changed')
