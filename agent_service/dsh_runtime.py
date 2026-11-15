"""Run the pinned upstream DSH loop without credentials or direct host tools.

The parent handlers own authorization, durable intents, accounting and recovery.
This module never resumes/replays a process and never calls a model itself.
Node permissions plus the inspected network guard reduce privileges; they are
not an operating-system sandbox for malicious upstream JavaScript.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
import subprocess
from threading import Event, Thread
import time
from typing import Callable


VERSION = '0.2.2-rc.1'
SOURCE_COMMIT = 'fcc0ad462172522aaf5c93a7b2e01f6b9f0b0159'
LOCK_SHA256 = '96af8ac0ea90cddb1a5ebdbee1d610aee060fa4b1c02978b4fc0c1390018f635'
TREE_SHA256 = '9a97fa4b9373cd9ae2a37bf70ba4331795c00253a36f69b74c3f64f91d67e7c7'
PROTOCOL = 'jarvis-dsh-v1'
MAX_WIRE_BYTES = 2 * 1024 * 1024
BRIDGE = Path(__file__).with_name('dsh_bridge.mjs').resolve()


class DSHRuntimeError(ValueError):
    """A stopped or invalid DSH run; callers must not automatically replay it."""


@dataclass(frozen=True)
class RuntimeSpec:
    root: Path
    node: Path
    bridge: Path = BRIDGE
    lock_sha256: str = LOCK_SHA256
    tree_sha256: str = TREE_SHA256

    def command(self) -> list[str]:
        return [str(self.node), '--permission', '--disable-warning=ExperimentalWarning',
                f'--allow-fs-read={self.root}', f'--allow-fs-read={self.bridge}',
                str(self.bridge), str(self.root)]


def runtime_spec(root: Path | str | None = None) -> RuntimeSpec:
    """Verify the exact installed files; downloading/installing is never implicit."""
    runtime = (Path(root) if root else Path(__file__).resolve().parents[1] /
               'data/dsh-isolation/runtime').resolve()
    lock = runtime / 'package-lock.json'
    if not lock.is_file() or sha256(lock.read_bytes()).hexdigest() != LOCK_SHA256:
        raise DSHRuntimeError('DSH pinned lockfile missing or changed')
    modules = runtime / 'node_modules'
    files = {}
    for path in sorted(modules.rglob('*')):
        if path.is_symlink():
            raise DSHRuntimeError('DSH package symlink refused')
        if path.is_file():
            files[path.relative_to(runtime).as_posix()] = sha256(path.read_bytes()).hexdigest()
    tree = sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if tree != TREE_SHA256:
        raise DSHRuntimeError('DSH pinned package tree changed')
    node = shutil.which('node')
    if not node:
        raise DSHRuntimeError('Node 24.9 or newer required')
    version = subprocess.run([node, '--version'], capture_output=True, text=True,
                             check=True, timeout=10).stdout.strip()
    parts = tuple(int(part) for part in version.removeprefix('v').split('.')[:3])
    if parts < (24, 9, 0):
        raise DSHRuntimeError('Node 24.9 or newer required')
    return RuntimeSpec(runtime, Path(node).resolve())


def child_environment() -> dict[str, str]:
    """An explicit credential-free environment, excluding NODE_OPTIONS as well."""
    allowed = {'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP'}
    result = {key: os.environ[key] for key in allowed if key in os.environ}
    result['NODE_NO_WARNINGS'] = '1'
    return result


class DSHProcess:
    def __init__(self, spec: RuntimeSpec):
        self.spec = spec

    def run(self, init: dict, model_handler: Callable[[dict], dict],
            tool_handler: Callable[[dict], dict], *, timeout_seconds: float = 180,
            on_event: Callable[[dict], None] | None = None,
            should_stop: Callable[[], bool] = lambda: False) -> dict:
        """One fresh upstream run; handler exceptions/EOF/timeout stop immediately.

        A tool denial intended for replanning should be returned as JSON by the
        parent. Unknown external effects must raise and remain in its journal.
        """
        if timeout_seconds <= 0:
            raise DSHRuntimeError('DSH timeout must be positive')
        if init.get('protocol', PROTOCOL) != PROTOCOL or init.get('kind', 'init') != 'init':
            raise DSHRuntimeError('DSH invalid initialization envelope')
        process = subprocess.Popen(self.spec.command(), cwd=self.spec.root,
                                   env=child_environment(), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        lines: Queue = Queue(maxsize=32)
        overflow = Event()
        stderr = bytearray()

        def enqueue(value):
            try:
                lines.put(value, timeout=.5)
            except Full:
                overflow.set()

        def read_output():
            try:
                while True:
                    line = process.stdout.readline(MAX_WIRE_BYTES + 2)
                    if not line:
                        enqueue(None)
                        return
                    if len(line) > MAX_WIRE_BYTES + 1 or not line.endswith(b'\n'):
                        enqueue(DSHRuntimeError('DSH output line exceeds limit'))
                        return
                    enqueue(line)
                    if overflow.is_set():
                        return
            except Exception as exc:
                enqueue(exc)

        def read_errors():
            while chunk := process.stderr.read(1024):
                if len(stderr) < 8000:
                    stderr.extend(chunk[:8000 - len(stderr)])

        def send(message):
            raw = json.dumps({'protocol': PROTOCOL, **message}, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode('utf-8') + b'\n'
            if len(raw) > MAX_WIRE_BYTES:
                raise DSHRuntimeError('DSH input line exceeds limit')
            process.stdin.write(raw)
            process.stdin.flush()

        output_thread = Thread(target=read_output, daemon=True)
        error_thread = Thread(target=read_errors, daemon=True)
        output_thread.start()
        error_thread.start()
        seen = set()
        request_counts = {'model': 0, 'tool': 0}
        started = time.monotonic()
        try:
            send({'kind': 'init', **init})
            while True:
                if overflow.is_set():
                    raise DSHRuntimeError('DSH output queue overflow')
                if should_stop():
                    raise DSHRuntimeError('DSH parent cancelled; no replay')
                if time.monotonic() - started >= timeout_seconds:
                    raise DSHRuntimeError('DSH runtime timed out; no replay')
                try:
                    raw = lines.get(timeout=min(.1, timeout_seconds))
                except Empty:
                    continue
                if raw is None:
                    detail = stderr.decode('utf-8', errors='replace')
                    raise DSHRuntimeError(f'DSH unexpected EOF: {detail}')
                if isinstance(raw, Exception):
                    raise DSHRuntimeError(str(raw))
                try:
                    message = json.loads(raw)
                except (UnicodeError, ValueError) as exc:
                    raise DSHRuntimeError('DSH non-JSON output') from exc
                if not isinstance(message, dict) or message.get('protocol') != PROTOCOL:
                    raise DSHRuntimeError('DSH output protocol mismatch')
                if on_event:
                    on_event(message)
                if overflow.is_set():
                    raise DSHRuntimeError('DSH output queue overflow')
                kind = message.get('kind')
                if kind == 'fatal':
                    raise DSHRuntimeError(f'DSH child failed: {message.get("error")}')
                if kind == 'finished':
                    process.stdin.close()
                    try:
                        code = process.wait(timeout=5)
                    except subprocess.TimeoutExpired as exc:
                        raise DSHRuntimeError('DSH failed to exit after finished') from exc
                    if code:
                        raise DSHRuntimeError(f'DSH exited with status {code}')
                    return message
                request_id = message.get('id')
                if kind != 'request' or not isinstance(request_id, str) or request_id in seen:
                    raise DSHRuntimeError('DSH invalid or duplicate request')
                seen.add(request_id)
                payload = message.get('payload')
                if not isinstance(payload, dict) or payload.get('request_id') != request_id:
                    raise DSHRuntimeError('DSH request identity mismatch')
                request_kind = message.get('request_kind')
                handler = {'model': model_handler, 'tool': tool_handler}.get(request_kind)
                if not handler:
                    raise DSHRuntimeError('DSH forbidden request kind')
                request_counts[request_kind] += 1
                if request_counts[request_kind] > 8:
                    raise DSHRuntimeError('DSH parent request limit reached; no replay')
                result = handler(payload)
                if should_stop() or time.monotonic() - started >= timeout_seconds:
                    raise DSHRuntimeError('DSH stopped after parent handler; no replay')
                send({'kind': 'response', 'id': request_id, 'ok': True, 'result': result})
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream and not stream.closed:
                    stream.close()
            output_thread.join(timeout=1)
            error_thread.join(timeout=1)
