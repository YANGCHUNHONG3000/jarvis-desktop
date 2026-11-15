"""Loopback transport for an upstream DSH profile; no agent loop or real key in Node.

Native completions use the existing CloudClient and ledger. SSE is buffered:
the whole provider response is accounted and saved before DSH sees any output.
"""
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
import time

from .computer import write_new
from .dsh_native_input import JSON_SHAPES_VERSION, VERSION
from .model import CloudClient, ModelError
from .openai_profile import MODEL


PREFLIGHT_FAILURE = {'schema': 1, 'code': 'model_network_failed', 'phase': 'preflight',
                     'reservation_started': False, 'paid_post_started': False}
MAX_PREFLIGHT_ATTEMPTS = 3


def input_policy(configuration):
    """Resolve the transport-bound policy; historical transports default to v1."""
    if type(configuration) is not dict:
        raise ValueError('native_gateway_input_policy_invalid')
    policy = configuration.get('input_policy', VERSION)
    if type(policy) is not str or policy not in (VERSION, JSON_SHAPES_VERSION):
        raise ValueError('native_gateway_input_policy_invalid')
    return policy


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def completion_chunks(completion):
    """Expose native tool calls unchanged, including multiple calls in one turn."""
    choice = completion['choices'][0]
    message = choice['message']
    base = {k: completion[k] for k in ('id', 'created', 'model')}
    base['object'] = 'chat.completion.chunk'
    delta = {'role': 'assistant'}
    if message.get('content') is not None:
        delta['content'] = message['content']
    if message.get('refusal'):
        delta['refusal'] = message['refusal']
    if message.get('tool_calls'):
        delta['tool_calls'] = [dict(call, index=i) for i, call in enumerate(message['tool_calls'])]
    yield {**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]}
    yield {**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': choice['finish_reason']}]}
    yield {**base, 'choices': [], 'usage': completion['usage']}


class NativeGateway:
    def __init__(self, root, *, client_factory=None, windows=None, office=None, web=None, agent_desktop=None, unified=None, max_calls=20, expected_history=None, input_policy=None):
        self.input_policy = VERSION if input_policy is None else input_policy
        if type(self.input_policy) is not str or self.input_policy not in (VERSION, JSON_SHAPES_VERSION):
            raise ValueError('native_gateway_input_policy_invalid')
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink() or not 1 <= max_calls <= 100:
            raise ValueError('native_gateway_invalid_scope')
        self.client_factory = client_factory or (lambda: CloudClient(deadline=time.monotonic() + 120))
        self.production = client_factory is None
        self.windows = windows
        self.office = office
        self.web = web
        self.agent_desktop = agent_desktop
        self.unified = unified
        if unified is not None and (agent_desktop is not None or web is not None
                or windows is not unified.windows_handler or office is not unified.office_handler):
            raise ValueError('native_gateway_unified_scope_invalid')
        if agent_desktop is not None and any(item is not None for item in (windows, office, web)):
            raise ValueError('native_gateway_agent_desktop_scope_exclusive')
        self.web_token = secrets.token_urlsafe(32) if web is not None else None
        if web is not None:
            web.bind_token(self.web_token)
        self.max_calls = max_calls
        if expected_history is not None and (type(expected_history) is not list or not expected_history
                or any(type(message) is not dict or message.get('role') not in ('user', 'assistant', 'tool')
                       for message in expected_history)):
            raise ValueError('native_gateway_resume_history_invalid')
        self.expected_history = (json.loads(encoded(expected_history)) if expected_history is not None else None)
        self.native_compaction = agent_desktop is not None and expected_history is not None
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        configuration = {'schema': 2, 'production': self.production,
            'model': MODEL, 'upstream_stream': False, 'client_stream': 'buffered_sse',
            'shared_ledger': 'existing CloudClient default', 'max_calls': max_calls,
            'max_preflight_attempts': MAX_PREFLIGHT_ATTEMPTS}
        if self.expected_history is not None:
            configuration['expected_history_sha256'] = sha256(encoded(self.expected_history)).hexdigest()
        if self.native_compaction:
            from .dsh_native_compaction import POLICY
            configuration['resume_compaction'] = POLICY
        if input_policy is not None:
            configuration['input_policy'] = self.input_policy
        write_path = self.root / 'transport.json'
        self.schema = configuration['schema']
        if write_path.exists():
            legacy = {k: v for k, v in configuration.items() if k != 'max_preflight_attempts'}
            legacy['schema'] = 1
            previous = json.loads(write_path.read_text('utf-8'))
            compatible = (configuration, legacy) if input_policy is None else (configuration,)
            if previous not in compatible:
                raise ValueError('native_gateway_configuration_changed')
            self.schema = previous['schema']
        else:
            write_new(write_path, configuration)
        self.blocked = (self.root / 'blocked.json').exists()
        self.calls = len(list(self.root.glob('call-*/intent.json')))
        # A crashed dispatch cannot be converted into a fresh request by changing ID.
        for folder in self.root.glob('call-*'):
            try:
                self._cached(folder, folder.name.removeprefix('call-'))
            except ValueError:
                self.blocked = True

    def _cached(self, folder, fingerprint):
        try:
            intent = json.loads((folder / 'intent.json').read_text('utf-8'))
            request = (folder / 'request.json').read_bytes()
            reply = json.loads((folder / 'response.json').read_text('utf-8'))
            if (intent['request_sha256'] != fingerprint
                    or sha256(request).hexdigest() != intent['request_file_sha256']
                    or sha256(encoded(json.loads(request))).hexdigest() != fingerprint
                    or reply['sha256'] != sha256(encoded(reply['completion'])).hexdigest()):
                raise ValueError()
            if self.schema == 2 and intent.get('automatic_retry') != 'proven_preflight_only':
                raise ValueError()
            if intent.get('automatic_retry') == 'proven_preflight_only':
                from .dsh_native_recovery import validate_attempts, validate_projection
                validate_projection(folder, intent, json.loads(request), policy=self.input_policy)
                validate_attempts(folder, fingerprint, completion=reply['completion'], ledger=reply['ledger'])
            return reply['completion']
        except (ValueError, KeyError, OSError, TypeError):
            self.block('changed_or_incomplete_call')
            raise ValueError('native_gateway_unknown_no_replay') from None

    def block(self, reason='unknown_outcome'):
        self.blocked = True
        path = self.root / 'blocked.json'
        if not path.exists():
            write_new(path, {'reason': reason, 'automatic_replay': False})

    def complete(self, body):
        allowed = {'model', 'messages', 'tools', 'stream', 'stream_options', 'max_tokens',
                   'max_completion_tokens', 'temperature', 'top_p', 'reasoning_effort',
                   'tool_choice', 'parallel_tool_calls', 'store'}
        if (type(body) is not dict or set(body) - allowed or body.get('model') != MODEL
                or type(body.get('messages')) is not list or type(body.get('tools', [])) is not list
                or body.get('store', False) is not False
                or body.get('reasoning_effort', 'none') not in ('none', None)
                or body.get('tool_choice', 'auto') != 'auto'
                or body.get('temperature') is not None or body.get('top_p') is not None
                or body.get('parallel_tool_calls', True) is not True):
            raise ValueError('native_gateway_request_invalid')
        limit = body.get('max_completion_tokens', body.get('max_tokens', 4096))
        if type(limit) is not int or not 1 <= limit <= 8192:
            raise ValueError('native_gateway_token_limit')
        if self.expected_history is not None:
            # Restore the exact first context. Only the new desktop pilot may
            # later use the pinned SDK's exact read-result projection; original
            # receipts, action results and the resumed user remain unchanged.
            from .dsh_native_compaction import resume_prefix, history_prefix, first_resume_call, validate_first_order
            messages = [m for m in body['messages'] if type(m) is dict and m.get('role') != 'system']
            if self.native_compaction and self.calls > 0:
                requests = {p.name: json.loads((p / 'request.json').read_text('utf-8'))
                            for p in self.root.glob('call-*')}
                first = first_resume_call(requests, self.expected_history)
                validate_first_order({name: json.loads((self.root / name / 'intent.json').read_text('utf-8'))
                                      for name in requests}, first)
                self._cached(self.root / first, first.removeprefix('call-'))
                anchor = [m for m in requests[first]['messages'] if m.get('role') != 'system']
                if not history_prefix(body['messages'], anchor, allow_prune=True):
                    raise ValueError('native_gateway_resume_history_changed')
            elif (not resume_prefix(body['messages'], self.expected_history)
                    or self.native_compaction and len(messages) != len(self.expected_history) + 1):
                raise ValueError('native_gateway_resume_history_changed')
        # Rendering preferences must not defeat paid-call deduplication.
        request = {k: v for k, v in body.items() if k not in ('stream', 'stream_options')}
        fingerprint = sha256(encoded(request)).hexdigest()
        folder = self.root / ('call-' + fingerprint)
        with self.lock:
            if self.blocked:
                raise ValueError('native_gateway_unknown_no_replay')
            if self.agent_desktop is not None:
                from .dsh_native_agent_pause import capture_pause
                capture_pause(self, request)
            if self.unified is not None:
                from .dsh_native_unified_pause import capture_pause
                capture_pause(self, request)
            if folder.exists():
                return self._cached(folder, fingerprint)
            if self.calls >= self.max_calls:
                raise ValueError('native_gateway_trial_call_limit')
            folder.mkdir()
            write_new(folder / 'request.json', request)
            from .dsh_native_input import project_request
            wire, projection = project_request(request, policy=self.input_policy)
            write_new(folder / 'wire-request.json', wire)
            write_new(folder / 'projection.json', projection)
            client = self.client_factory()
            if type(client) is CloudClient:
                prior_cancel = client.should_stop
                client.should_stop = lambda: self.blocked or prior_cancel()
            if self.production:
                from .budget import DEFAULT_LEDGER
                from .model_policy import PERMISSION
                if (type(client) is not CloudClient or client.ledger.path.resolve() != Path(DEFAULT_LEDGER).resolve()
                        or client.permission_path.resolve() != Path(PERMISSION).resolve() or client.key_path is not None):
                    raise ValueError('native_gateway_shared_ledger_required')
            write_new(folder / 'intent.json', {'request_sha256': fingerprint,
                'request_file_sha256': sha256((folder / 'request.json').read_bytes()).hexdigest(),
                'wire_file_sha256': sha256((folder / 'wire-request.json').read_bytes()).hexdigest(),
                'projection_file_sha256': sha256((folder / 'projection.json').read_bytes()).hexdigest(),
                'started_at': time.time(), 'automatic_retry': 'proven_preflight_only',
                'max_preflight_attempts': MAX_PREFLIGHT_ATTEMPTS})
            self.calls += 1
            start = time.monotonic()
            try:
                for number in range(1, MAX_PREFLIGHT_ATTEMPTS + 1):
                    if self.blocked:
                        raise ModelError('model_cancelled')
                    attempt = folder / f'attempt-{number:02d}'
                    attempt.mkdir()
                    write_new(attempt / 'intent.json', {'request_sha256': fingerprint,
                        'attempt': number, 'started_at': time.time()})
                    try:
                        result = client.complete_chat(wire['messages'], wire.get('tools', []), max_tokens=limit)
                    except Exception as exc:
                        proof = getattr(client, 'last_failure', None)
                        retryable = (type(exc) is ModelError and str(exc) == 'model_network_failed'
                            and not self.blocked and client.last_call is None and proof == PREFLIGHT_FAILURE)
                        write_new(attempt / 'failed.json', {'ledger': client.last_call,
                            'preflight_proof': proof if retryable else None,
                            'automatic_retry': retryable and number < MAX_PREFLIGHT_ATTEMPTS})
                        if not retryable or number == MAX_PREFLIGHT_ATTEMPTS:
                            raise
                        time.sleep(0.25 * number)
                        continue
                    write_new(attempt / 'completed.json', {'ledger': client.last_call,
                        'completion_sha256': sha256(encoded(result)).hexdigest()})
                    break
                if self.production:
                    from .dsh_model import ledger_proof
                    ledger_proof(client)
                write_new(folder / 'response.json', {'completion': result,
                    'sha256': sha256(encoded(result)).hexdigest(), 'ledger': client.last_call,
                    'elapsed_seconds': time.monotonic() - start})
                return result
            except Exception as exc:
                self.block('model_call_failed_no_replay')
                code = str(exc) if isinstance(exc, ModelError) and re.fullmatch(r'[a-z0-9_]{1,100}', str(exc)) else type(exc).__name__
                write_new(folder / 'failed.json', {'code': code, 'ledger': client.last_call,
                    'elapsed_seconds': time.monotonic() - start, 'automatic_retry': False,
                    'preflight_proof': (getattr(client, 'last_failure', None)
                        if type(exc) is ModelError and code == 'model_network_failed'
                        and client.last_call is None else None)})
                raise ValueError('native_gateway_model_call_stopped') from None

    def windows_call(self, value):
        if self.blocked or self.windows is None:
            raise ValueError('native_gateway_windows_unavailable')
        if (type(value) is not dict or set(value) != {'name', 'arguments', 'call_id'}
                or value['name'] not in ('desktop_observe', 'desktop_step')
                or type(value['call_id']) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['call_id'])):
            raise ValueError('native_gateway_windows_invalid')
        try:
            result = self.windows.tool_handler({'name': value['name'], 'arguments': value['arguments'],
                'request_id': value['call_id'], 'call_id': value['call_id']})
        except Exception:
            self.block('windows_call_stopped')
            raise
        if result.get('state') == 'unknown':
            self.block('windows_unknown')
        return result

    def office_call(self, value):
        if self.blocked or self.office is None:
            raise ValueError('native_gateway_office_unavailable')
        if (type(value) is not dict or set(value) != {'name', 'arguments', 'call_id'}
                or value['name'] not in ('office_observe', 'office_edit')
                or type(value['call_id']) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', value['call_id'])):
            raise ValueError('native_gateway_office_invalid')
        try:
            result = self.office.tool_handler({'name': value['name'], 'arguments': value['arguments'],
                'request_id': value['call_id'], 'call_id': value['call_id']})
        except Exception:
            self.block('office_call_stopped')
            raise
        if result.get('state') == 'unknown' or result.get('effects') == 'unknown':
            self.block('office_unknown')
        return result

    def web_call(self, value):
        if self.blocked or self.web is None:
            raise ValueError('native_gateway_web_unavailable')
        return self.web.dispatch(value)

    def agent_desktop_call(self, value):
        if self.blocked or self.agent_desktop is None:
            raise ValueError('native_gateway_agent_desktop_unavailable')
        result = self.agent_desktop.tool_call(value)
        if result.get('unknown') is True:
            self.block('agent_desktop_unknown')
        return result


@contextmanager
def serve(gateway):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # Never emit request headers, prompts, or provider errors.

        def reply(self, code, value):
            raw = encoded(value)
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def authorized(self):
            expected = gateway.web_token if self.path == '/jarvis/web' else gateway.token
            return type(expected) is str and hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + expected)

        def do_GET(self):
            if not self.authorized():
                return self.reply(403, {'error': {'message': 'local_authorization_required'}})
            if self.path == '/v1/models':
                return self.reply(200, {'object': 'list', 'data': [{'id': MODEL, 'object': 'model'}]})
            self.reply(404, {'error': {'message': 'unsupported_endpoint'}})

        def do_POST(self):
            if not self.authorized():
                return self.reply(403, {'error': {'message': 'local_authorization_required'}})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 2_000_000 or self.headers.get('Transfer-Encoding'):
                    raise ValueError('invalid_request_size')
                body = json.loads(self.rfile.read(size))
                if self.path == '/jarvis/block':
                    gateway.block('tool_unknown')
                    return self.reply(200, {'blocked': True})
                if self.path == '/jarvis/windows':
                    return self.reply(200, gateway.windows_call(body))
                if self.path == '/jarvis/office':
                    return self.reply(200, gateway.office_call(body))
                if self.path == '/jarvis/web':
                    return self.reply(200, gateway.web_call(body))
                if self.path == '/jarvis/agent-desktop':
                    return self.reply(200, gateway.agent_desktop_call(body))
                if self.path != '/v1/chat/completions':
                    return self.reply(404, {'error': {'message': 'unsupported_endpoint'}})
                completion = gateway.complete(body)
                if body.get('stream') is not True:
                    return self.reply(200, completion)
                raw = b''.join(b'data: ' + encoded(chunk) + b'\n\n' for chunk in completion_chunks(completion)) + b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (ValueError, KeyError, TypeError):
                self.reply(400, {'error': {'message': 'jarvis_request_stopped', 'type': 'invalid_request_error'}})

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield 'http://127.0.0.1:' + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
