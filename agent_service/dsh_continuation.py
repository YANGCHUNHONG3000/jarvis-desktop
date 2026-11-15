"""Live, scoped continuation capability; never a persisted restart permission."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .computer import ComputerError, digest

_ACTIVE = ContextVar('dsh_continuation', default=None)


class ContinuationGuard:
    def __init__(self, namespace, configurations, verify, halted):
        self.namespace, self.configurations = namespace, configurations
        self.verify, self.halted, self.live = verify, halted, False

    @contextmanager
    def activate(self):
        token = _ACTIVE.set(self)
        self.live = True
        try:
            yield self
        finally:
            self.live = False
            _ACTIVE.reset(token)

    def __call__(self, session, name, arguments, request_id):
        try:
            if (_ACTIVE.get() is not self or not self.live or self.halted.is_set()
                    or type(request_id) is not str or not request_id.startswith(self.namespace)
                    or self.configurations.get(str(Path(session.root))) != digest(session._configuration())):
                raise ComputerError('dsh_continuation_guard_required')
            self.verify()
        except Exception:
            self.halted.set()
            raise


def check_guard(guard):
    if guard is not None and type(guard) is not ContinuationGuard:
        raise ComputerError('dsh_continuation_guard_invalid')
