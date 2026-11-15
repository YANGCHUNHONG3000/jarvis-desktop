"""Job-scoped, loopback-only OpenAI compatibility bridge to the shared ledger.

This module never accepts a provider, credential, upstream URL or tool call.
Injected clients are explicitly test doubles and cannot produce production proof.
"""
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import math
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from .model import CloudClient
from . import budget, model_policy


MODEL_ALIAS = "jarvis-development"
MAX_BODY_BYTES = 96 * 1024
MAX_JOB_CALLS = 2


class GatewayError(ValueError):
    """Safe, fixed error code suitable for the local compatibility response."""


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GatewayError("gateway_duplicate_key")
        result[key] = value
    return result


def _write_new(path, value):
    """Exclusive, durable evidence: an existing receipt is never replaced."""
    import os
    encoded = _encode(value)
    with path.open("xb") as handle:
        handle.write(encoded)
        handle.flush()
        os.fsync(handle.fileno())
    return sha256(encoded).hexdigest()


def _validated(body):
    allowed = {"model", "messages", "stream", "max_tokens", "max_completion_tokens",
               "temperature", "response_format", "stream_options"}
    if not isinstance(body, dict) or set(body) - allowed:
        raise GatewayError("gateway_input_invalid")
    if body.get("model") != MODEL_ALIAS or type(body.get("stream", False)) is not bool:
        raise GatewayError("gateway_model_invalid")
    if "max_tokens" in body and "max_completion_tokens" in body:
        raise GatewayError("gateway_max_tokens_invalid")
    maximum = body.get("max_tokens", body.get("max_completion_tokens", 4096))
    if type(maximum) is not int or not 1 <= maximum <= 4096:
        raise GatewayError("gateway_max_tokens_invalid")
    if "temperature" in body:
        temperature = body["temperature"]
        if (type(temperature) not in (int, float) or not math.isfinite(temperature)
                or not 0 <= temperature <= 2):
            raise GatewayError("gateway_temperature_unsupported")
    if "stream_options" in body:
        options = body["stream_options"]
        if (not isinstance(options, dict) or set(options) != {"include_usage"}
                or options["include_usage"] is not True):
            raise GatewayError("gateway_stream_options_invalid")
    if "response_format" in body and body["response_format"] != {"type": "json_object"}:
        raise GatewayError("gateway_response_format_invalid")
    messages = body.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 32:
        raise GatewayError("gateway_messages_invalid")
    systems, history = [], []
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {"role", "content"}
                or message["role"] not in ("system", "user", "assistant")
                or not isinstance(message["content"], str) or not message["content"].strip()
                or "\x00" in message["content"]):
            raise GatewayError("gateway_messages_invalid")
        if message["role"] == "system":
            if history:
                raise GatewayError("gateway_system_position_invalid")
            systems.append(message["content"])
        else:
            history.append(message)
    if not history or history[-1]["role"] != "user":
        raise GatewayError("gateway_user_required")
    system = "Return a JSON object only. Tools are disabled.\n" + "\n".join(systems)
    user = _encode(history).decode("utf-8")
    if len(system) > 12000 or len(user) > 48000:
        raise GatewayError("gateway_messages_too_large")
    # Reject oversized direct calls, lone surrogates and non-finite JSON before intent.
    if len(_encode(body)) > MAX_BODY_BYTES:
        raise GatewayError("gateway_body_length_invalid")
    return system, user, maximum


class DevelopmentGateway:
    """One job, at most two unique requests; no recovery/replay of unknown calls.

    ``evidence_root`` must not exist. Use as a context manager, then give the
    isolated client ``url`` (including /v1), ``token`` and ``MODEL_ALIAS``.
    ``request_text`` binds the complete, exact single user prompt, including a
    standalone ``JARVIS_DEVELOPMENT_REQUEST:<request_marker>`` line. History and
    prompt wrappers are rejected rather than borrowing authorization.
    The bearer is ephemeral local authentication, never a provider API key.
    ``client_factory`` is for offline tests only and receives deadline/should_stop.
    """

    def __init__(self, evidence_root, *, request_marker, request_text,
                 client_factory=None, deadline_seconds=120):
        if not isinstance(request_marker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_marker):
            raise GatewayError("gateway_request_marker_invalid")
        marker_line = "JARVIS_DEVELOPMENT_REQUEST:" + request_marker
        if (not isinstance(request_text, str) or not 1 <= len(request_text) <= 48000
                or marker_line not in request_text.splitlines()
                or "\x00" in request_text):
            raise GatewayError("gateway_request_text_invalid")
        try:
            request_text_hash = sha256(request_text.encode("utf-8")).hexdigest()
        except UnicodeError:
            raise GatewayError("gateway_request_text_invalid") from None
        if (type(deadline_seconds) not in (int, float) or not math.isfinite(deadline_seconds)
                or not 1 <= deadline_seconds <= 390):
            raise GatewayError("gateway_deadline_invalid")
        self.evidence_root = Path(evidence_root).resolve()
        self.receipt_path = self.evidence_root / "stopped.json"
        self._factory = client_factory
        self._request_marker = marker_line
        self._request_text = request_text
        self._request_text_hash = request_text_hash
        self.production = client_factory is None
        self._duration = deadline_seconds
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._entered = False
        self._calls = 0
        self._blocked = False
        self._cache = {}
        self.url = None
        self.token = None

    def __enter__(self):
        if self._entered or self._stopped.is_set():
            raise GatewayError("gateway_already_used")
        self._entered = True
        self.evidence_root.mkdir(parents=True, exist_ok=False)
        self._deadline = time.monotonic() + self._duration
        self.token = secrets.token_urlsafe(32)
        _write_new(self.evidence_root / "started.json", {
            "schema": 1, "proof_kind": "production" if self.production else "test_double",
            "model_alias": MODEL_ALIAS, "call_limit": MAX_JOB_CALLS,
            "deadline_seconds": self._duration, "automatic_tasks": False,
            "request_marker_sha256": sha256(self._request_marker.encode()).hexdigest(),
            "request_text_sha256": self._request_text_hash,
            "compatibility": {"stream": "application/json", "temperature": "accepted_ignored",
                              "max_tokens_default": 4096},
        })
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                pass  # Never log bearer, prompts, paths or response content.

            def setup(self):
                super().setup()
                self.connection.settimeout(min(5, gateway._duration))

            def _reply(self, status, body):
                encoded = _encode(body)
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(encoded)
                except (OSError, TimeoutError):
                    pass

            def _authorized(self):
                values = self.headers.get_all("Authorization", [])
                expected = "Bearer " + gateway.token
                hosts = self.headers.get_all("Host", [])
                return (hosts == ["127.0.0.1:%d" % gateway._server.server_port]
                        and len(values) == 1
                        and hmac.compare_digest(values[0].encode(), expected.encode()))

            def do_GET(self):
                if not self._authorized():
                    self._reply(401, {"error": {"code": "gateway_auth_required"}})
                elif self.path != "/v1/models":
                    self._reply(404, {"error": {"code": "gateway_path_rejected"}})
                elif gateway._stopped.is_set() or time.monotonic() >= gateway._deadline:
                    self._reply(410, {"error": {"code": "gateway_stopped"}})
                else:
                    self._reply(200, {"object": "list", "data": [{
                        "id": MODEL_ALIAS, "object": "model", "created": 0,
                        "owned_by": "jarvis-local-gateway"}]})

            def do_POST(self):
                if not self._authorized():
                    self._reply(401, {"error": {"code": "gateway_auth_required"}})
                    return
                if self.path != "/v1/chat/completions":
                    self._reply(404, {"error": {"code": "gateway_path_rejected"}})
                    return
                try:
                    lengths = self.headers.get_all("Content-Length", [])
                    if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                            or not lengths[0].isascii() or not lengths[0].isdigit()
                            or not 1 <= int(lengths[0]) <= MAX_BODY_BYTES):
                        raise GatewayError("gateway_body_length_invalid")
                    if self.headers.get_content_type() != "application/json":
                        raise GatewayError("gateway_content_type_invalid")
                    encoded = self.rfile.read(int(lengths[0]))
                    if len(encoded) != int(lengths[0]):
                        raise GatewayError("gateway_body_incomplete")
                    body = json.loads(encoded.decode("utf-8"), object_pairs_hook=_unique,
                                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                    result = gateway.complete(body)
                except GatewayError as exc:
                    self._reply(400, {"error": {"code": str(exc)}})
                except (ValueError, UnicodeError, RecursionError, OSError):
                    self._reply(400, {"error": {"code": "gateway_request_invalid"}})
                except Exception:
                    self._reply(503, {"error": {"code": "gateway_unavailable"}})
                else:
                    self._reply(200, result)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = "http://127.0.0.1:%d/v1" % self._server.server_port
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def _live(self):
        if not hasattr(self, "_deadline") or self._stopped.is_set() or time.monotonic() >= self._deadline:
            raise GatewayError("gateway_stopped")

    def _ledger_proof(self, client):
        call = client.last_call
        if not isinstance(call, dict) or call.get("state") != "settled":
            raise GatewayError("gateway_model_proof_invalid")
        if (call.get("provider") != "openai" or not call.get("model")
                or call.get("model") != call.get("returned_model")):
            raise GatewayError("gateway_model_identity_invalid")
        if not self.production:
            return {"proof_kind": "test_double", "last_call": call}
        if (type(client) is not CloudClient
                or client.ledger.path.resolve() != Path(budget.DEFAULT_LEDGER).resolve()):
            raise GatewayError("gateway_shared_ledger_invalid")
        ledger_uri = Path(budget.DEFAULT_LEDGER).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(ledger_uri, uri=True) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM reservations WHERE id = ?",
                             (call.get("reservation_id"),)).fetchone()
        usage = call.get("usage", {})
        accounted = {name: usage.get(name) for name in
                     ("prompt_tokens", "completion_tokens", "total_tokens")}
        if (row is None or row["charge_micro"] != call.get("charged_micro")
                or row["settled_at"] is None or json.loads(row["usage_json"]) != accounted):
            raise GatewayError("gateway_shared_ledger_unproven")
        return {"proof_kind": "production", "last_call": call, "ledger_row": dict(row)}

    def complete(self, body):
        """Handle a validated compatibility request; never retries CloudClient."""
        system, user, maximum = _validated(body)
        users = [message for message in body["messages"] if message["role"] == "user"]
        latest = body["messages"][-1]
        if (len(users) != 1 or any(message["role"] == "assistant" for message in body["messages"])
                or latest["role"] != "user" or latest["content"] != self._request_text
                or self._request_marker not in latest["content"].splitlines()):
            raise GatewayError("gateway_request_not_armed")
        request_bytes = _encode(body)
        request_hash = sha256(request_bytes).hexdigest()
        with self._lock:
            self._live()
            if request_hash in self._cache:
                path, expected = self._cache[request_hash]
                encoded = path.read_bytes()
                if sha256(encoded).hexdigest() != expected:
                    self._blocked = True
                    raise GatewayError("gateway_response_changed")
                return json.loads(encoded)
            if self._blocked:
                raise GatewayError("gateway_unknown_no_replay")
            if self._calls >= MAX_JOB_CALLS:
                raise GatewayError("gateway_job_call_limit")
            call_root = self.evidence_root / ("call-%02d" % (self._calls + 1))
            call_root.mkdir(exist_ok=False)
            _write_new(call_root / "intent.json", {"schema": 1,
                "proof_kind": "production" if self.production else "test_double",
                "request_sha256": request_hash, "request": body,
                "system_sha256": sha256(system.encode()).hexdigest(),
                "user_sha256": sha256(user.encode()).hexdigest(), "max_tokens": maximum})
            self._calls += 1
            self._blocked = True  # A durable intent without a proven result is unknown.
            client = None
            try:
                self._live()
                if self.production:
                    if model_policy.read_permission().get("provider") != "openai":
                        raise GatewayError("gateway_existing_openai_required")
                    client = CloudClient(deadline=self._deadline, should_stop=self._stopped.is_set)
                else:
                    client = self._factory(deadline=self._deadline, should_stop=self._stopped.is_set)
                result = client.complete(system, user, max_tokens=maximum)
                if not isinstance(result, dict):
                    raise GatewayError("gateway_model_result_invalid")
                proof = self._ledger_proof(client)
                self._live()
                response = {"id": "chatcmpl-" + request_hash[:24], "object": "chat.completion",
                    "created": int(time.time()), "model": MODEL_ALIAS,
                    "choices": [{"index": 0, "message": {"role": "assistant",
                        "content": _encode(result).decode("utf-8")}, "finish_reason": "stop"}]}
                # Usage is copied only when present; no invented usage or cost.
                if isinstance(client.last_call.get("usage"), dict):
                    response["usage"] = client.last_call["usage"]
                response_hash = _write_new(call_root / "response.json", response)
                _write_new(call_root / "result.json", {"schema": 1, "state": "completed",
                    "request_sha256": request_hash, "response_sha256": response_hash,
                    "cloud_result_sha256": sha256(_encode(result)).hexdigest(), **proof})
            except Exception:
                _write_new(call_root / "unknown.json", {"schema": 1, "state": "unknown",
                    "request_sha256": request_hash,
                    "proof_kind": "production" if self.production else "test_double",
                    "last_call": getattr(client, "last_call", None)})
                raise GatewayError("gateway_cloud_unknown_no_replay") from None
            self._cache[request_hash] = (call_root / "response.json", response_hash)
            self._blocked = False
            return response

    def stop(self):
        """Stop accepting requests before waiting for any in-flight proof."""
        self._stopped.set()
        if not hasattr(self, "_server"):
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        with self._lock:
            if not self.receipt_path.exists():
                _write_new(self.receipt_path, {"schema": 1, "state": "stopped",
                    "proof_kind": "production" if self.production else "test_double",
                    "calls_claimed": self._calls, "unknown": self._blocked,
                    "automatic_tasks": False})

    def __exit__(self, *_args):
        self.stop()
