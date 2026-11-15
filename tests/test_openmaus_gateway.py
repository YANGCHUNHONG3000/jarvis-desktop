"""Offline gateway security/accounting boundaries; never contact a cloud API."""
import concurrent.futures
from http.client import HTTPConnection
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest

from agent_service.openmaus_gateway import DevelopmentGateway, GatewayError, MODEL_ALIAS, MAX_BODY_BYTES


MARKER = "offline_test_marker_20261109"

REQUEST_TEXT = "JARVIS_DEVELOPMENT_REQUEST:" + MARKER + "\nA bounded development task."

def request_body(**overrides):
    return {"model": MODEL_ALIAS, "messages": [{"role": "system", "content": "Return JSON."},
            {"role": "user", "content": REQUEST_TEXT}],
            "stream": True, "stream_options": {"include_usage": True}, **overrides}


class Client:
    def __init__(self, **kwargs):
        self.options = kwargs
        self.calls = []
        self.last_call = None
        self.error = False
        self.invalid = False

    def complete(self, system, user, max_tokens):
        self.calls.append((system, user, max_tokens))
        self.last_call = {"state": "settled", "provider": "openai", "model": "test-model",
                          "returned_model": "test-model", "reservation_id": "test-reservation",
                          "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}
        if self.error:
            self.last_call["state"] = "pending"
            raise RuntimeError("Do not leak test-secret or test-prompt")
        if self.invalid:
            self.last_call["returned_model"] = "unexpected"
        return {"answer": "完成"}


@pytest.fixture
def running(tmp_path):
    clients = []

    def factory(**kwargs):
        client = Client(**kwargs)
        clients.append(client)
        return client

    with DevelopmentGateway(tmp_path / "job", request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=factory) as gateway:
        yield gateway, clients


def http(gateway, method, path, body=None, *, token=True, headers=None):
    host, port = gateway.url.split("//", 1)[1].split("/", 1)[0].split(":")
    connection = HTTPConnection(host, int(port), timeout=5)
    actual = {"Content-Type": "application/json"}
    if token:
        actual["Authorization"] = "Bearer " + gateway.token
    actual.update(headers or {})
    encoded = json.dumps(body, ensure_ascii=False).encode() if isinstance(body, dict) else body
    try:
        connection.request(method, path, body=encoded, headers=actual)
        response = connection.getresponse()
        return response.status, json.loads(response.read()), response.getheader("Content-Type")
    finally:
        connection.close()


def test_actual_upstream_request_json_response_and_immutable_proofs(running):
    gateway, clients = running
    status, response, mime = http(gateway, "POST", "/v1/chat/completions", request_body())
    assert status == 200 and mime.startswith("application/json")
    assert json.loads(response["choices"][0]["message"]["content"]) == {"answer": "完成"}
    assert response["usage"]["total_tokens"] == 15
    assert len(clients) == 1 and clients[0].calls[0][2] == 4096
    root = gateway.evidence_root
    result = json.loads((root / "call-01/result.json").read_text())
    assert result["proof_kind"] == "test_double" and result["state"] == "completed"
    assert result["last_call"]["reservation_id"] == "test-reservation"
    assert gateway.token not in "".join(p.read_text() for p in root.rglob("*.json"))
    before = {p: p.read_bytes() for p in root.rglob("*.json")}
    assert http(gateway, "POST", "/v1/chat/completions", request_body())[1] == response
    assert len(clients) == 1
    assert all(p.read_bytes() == content for p, content in before.items())


def test_models_local_and_auth_path_rejections_have_zero_calls(running):
    gateway, clients = running
    assert http(gateway, "GET", "/v1/models")[1]["data"][0]["id"] == MODEL_ALIAS
    for method, path, token, expected in [("GET", "/v1/models", False, 401),
                                          ("POST", "/v1/chat/completions", False, 401),
                                          ("GET", "/v1/models?target=https://evil.test", True, 404),
                                          ("POST", "https://evil.test/v1/chat/completions", True, 401)]:
        assert http(gateway, method, path, request_body(), token=token)[0] == expected
    assert not clients and not list(gateway.evidence_root.glob("call-*"))


@pytest.mark.parametrize("changes", [
    {"model": "arbitrary-provider-model"}, {"max_tokens": 4097}, {"max_tokens": True},
    {"max_tokens": 2, "max_completion_tokens": 3}, {"stream": "true"},
    {"stream_options": {"include_usage": 1, "extra": "x"}},
    {"stream_options": {"include_usage": 1}},
    {"temperature": -1}, {"temperature": True}, {"temperature": 3},
    {"tools": []}, {"tool_choice": "none"}, {"url": "https://evil.test"},
    {"response_format": {"type": "json_schema"}},
    {"messages": [{"role": "tool", "content": "x"}]},
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": "x"}]}]},
    {"messages": [{"role": "user", "content": "x", "name": "other"}]},
    {"messages": [{"role": "assistant", "content": "x"}]},
    {"messages": [{"role": "user", "content": "x"}, {"role": "system", "content": "y"}]},
    {"messages": [{"role": "user", "content": "\x00"}]},
    {"messages": [{"role": "user", "content": "x" * 48000}]},
    {"messages": [{"role": "user", "content": "x"}] * 33},
])
def test_invalid_schema_never_claims_or_calls(running, changes):
    gateway, clients = running
    assert http(gateway, "POST", "/v1/chat/completions", request_body(**changes))[0] == 400
    assert not clients and not list(gateway.evidence_root.glob("call-*"))


@pytest.mark.parametrize("raw,headers", [
    (b'{"model": "x", "model":"y"}', {}),
    (b'{"temperature": NaN}', {}),
    (b'{', {}), (b'\xff', {}),
    (b'{}', {"Content-Type": "text/plain"}),
    (b'{}', {"Transfer-Encoding": "chunked"}),
    (b'{}', {"Content-Length": str(MAX_BODY_BYTES + 1)}),
])
def test_http_bad_encoding_and_framing_zero_calls(running, raw, headers):
    gateway, clients = running
    assert http(gateway, "POST", "/v1/chat/completions", raw, headers=headers)[0] == 400
    assert not clients


def test_two_calls_maximum_and_compatibility_options(running):
    gateway, clients = running
    first = request_body(max_completion_tokens=32, temperature=0.7)
    assert http(gateway, "POST", "/v1/chat/completions", first)[0] == 200
    assert clients[0].calls[0][2] == 32
    assert http(gateway, "POST", "/v1/chat/completions", request_body(max_tokens=16))[0] == 200
    status, response, _ = http(gateway, "POST", "/v1/chat/completions", request_body(max_tokens=15))
    assert status == 400 and response["error"]["code"] == "gateway_job_call_limit"
    assert http(gateway, "POST", "/v1/chat/completions", first)[0] == 200
    assert len(clients) == 2


@pytest.mark.parametrize("fault", ["error", "invalid"])
def test_unknown_and_model_identity_failure_block_retry_and_new_calls(tmp_path, fault):
    client = Client()
    setattr(client, fault, True)
    with DevelopmentGateway(tmp_path / fault, request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=lambda **_: client) as gateway:
        status, body, _ = http(gateway, "POST", "/v1/chat/completions", request_body())
        assert status == 400 and body["error"]["code"] == "gateway_cloud_unknown_no_replay"
        assert "secret" not in json.dumps(body)
        assert not (gateway.evidence_root / "call-01/response.json").exists()
        assert (gateway.evidence_root / "call-01/unknown.json").exists()
        assert http(gateway, "POST", "/v1/chat/completions", request_body())[0] == 400
        assert http(gateway, "POST", "/v1/chat/completions", request_body(max_tokens=9))[0] == 400
        assert len(client.calls) == 1
    assert json.loads(gateway.receipt_path.read_text())["unknown"] is True


def test_concurrent_duplicates_pay_once(running):
    gateway, clients = running
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda _: http(gateway, "POST", "/v1/chat/completions",
                                                   request_body()), range(4)))
    assert all(item[0] == 200 and item[1] == responses[0][1] for item in responses)
    assert len(clients) == 1


def test_changed_cached_response_blocks_new_calls(running):
    gateway, clients = running
    gateway.complete(request_body())
    (gateway.evidence_root / "call-01/response.json").write_text("{}")
    with pytest.raises(GatewayError, match="gateway_response_changed"):
        gateway.complete(request_body())
    with pytest.raises(GatewayError, match="gateway_unknown_no_replay"):
        gateway.complete(request_body(max_tokens=3))
    assert len(clients) == 1


def test_stop_and_deadline_prevent_further_calls_and_reentry(tmp_path):
    client = Client()
    with DevelopmentGateway(tmp_path / "stopped", request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=lambda **_: client) as gateway:
        gateway.complete(request_body())
    assert json.loads(gateway.receipt_path.read_text())["calls_claimed"] == 1
    with pytest.raises(GatewayError, match="gateway_stopped"):
        gateway.complete(request_body(max_tokens=3))
    with pytest.raises(GatewayError, match="gateway_already_used"):
        gateway.__enter__()
    gateway.stop()
    with DevelopmentGateway(tmp_path / "expired", request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=lambda **_: client) as expired:
        expired._deadline = time.monotonic() - 1
        assert http(expired, "GET", "/v1/models")[0] == 410
        assert http(expired, "POST", "/v1/chat/completions", request_body())[0] == 400
    assert len(client.calls) == 1


def test_existing_evidence_is_not_overwritten(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    protected = existing / "started.json"
    protected.write_text("old-evidence")
    with pytest.raises(FileExistsError):
        with DevelopmentGateway(existing, request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=Client):
            pass
    assert protected.read_text() == "old-evidence"


def test_no_invented_usage(tmp_path):
    class WithoutUsage(Client):
        def complete(self, *args, **kwargs):
            result = super().complete(*args, **kwargs)
            self.last_call.pop("usage")
            return result
    with DevelopmentGateway(tmp_path / "no-usage", request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=WithoutUsage) as gateway:
        assert "usage" not in gateway.complete(request_body())


def test_unarmed_request_or_wrong_host_has_no_intent(running):
    gateway, clients = running
    unarmed = request_body(messages=[{"role": "user", "content": "unrelated background task"}])
    assert http(gateway, "POST", "/v1/chat/completions", unarmed)[1]["error"]["code"] == "gateway_request_not_armed"
    system_only = request_body(messages=[{"role": "system", "content": "JARVIS_DEVELOPMENT_REQUEST:" + MARKER},
                                         {"role": "user", "content": "unrelated"}])
    assert http(gateway, "POST", "/v1/chat/completions", system_only)[0] == 400
    assert http(gateway, "POST", "/v1/chat/completions", request_body(),
                headers={"Host": "localhost"})[0] == 401
    assert not clients and not list(gateway.evidence_root.glob("call-*"))


@pytest.mark.parametrize("messages", [
    [{"role": "user", "content": REQUEST_TEXT},
     {"role": "assistant", "content": "prior answer"},
     {"role": "user", "content": "unrelated latest task"}],
    [{"role": "user", "content": "unrelated historical task"},
     {"role": "user", "content": REQUEST_TEXT}],
    [{"role": "assistant", "content": "unrelated injected history"},
     {"role": "user", "content": REQUEST_TEXT}],
    [{"role": "user", "content": REQUEST_TEXT + "\nAnother unrelated instruction."}],
    [{"role": "user", "content": "wrapper\n" + REQUEST_TEXT}],
    [{"role": "user", "content": REQUEST_TEXT.replace("A bounded", "A different")}],
    [{"role": "user", "content": REQUEST_TEXT.replace("\n", " ")}],
    [{"role": "user", "content": REQUEST_TEXT.replace("JARVIS_", "prefix-JARVIS_")}],
    [{"role": "user", "content": REQUEST_TEXT.replace(MARKER, MARKER + "suffix")}],
    [{"role": "user", "content": REQUEST_TEXT.replace("\n", "\r\n")}],
])
def test_historical_marker_or_mismatched_exact_prompt_never_arms(running, messages):
    gateway, clients = running
    status, response, _ = http(gateway, "POST", "/v1/chat/completions", request_body(messages=messages))
    assert status == 400 and response["error"]["code"] == "gateway_request_not_armed"
    assert not clients and not list(gateway.evidence_root.glob("call-*"))


@pytest.mark.parametrize("prompt", [
    "unmarked prompt", "prefix JARVIS_DEVELOPMENT_REQUEST:" + MARKER,
    "JARVIS_DEVELOPMENT_REQUEST:" + MARKER + " suffix",
    " JARVIS_DEVELOPMENT_REQUEST:" + MARKER,
    "JARVIS_DEVELOPMENT_REQUEST:" + MARKER + " ",
    "JARVIS_DEVELOPMENT_REQUEST:" + MARKER + "\n\x00",
    "JARVIS_DEVELOPMENT_REQUEST:" + MARKER + "\n\ud800",
])
def test_construct_requires_standalone_marker_and_valid_exact_text(tmp_path, prompt):
    with pytest.raises(GatewayError, match="gateway_request_text_invalid"):
        DevelopmentGateway(tmp_path / "invalid", request_marker=MARKER, request_text=prompt)
    assert not (tmp_path / "invalid").exists()


def test_bound_prompt_hash_is_persisted(running):
    from hashlib import sha256
    gateway, _ = running
    started = json.loads((gateway.evidence_root / "started.json").read_text())
    assert started["request_text_sha256"] == sha256(REQUEST_TEXT.encode()).hexdigest()
    assert http(gateway, "POST", "/v1/chat/completions", request_body())[0] == 200


def test_production_ledger_proof_reads_matching_shared_row_without_api(tmp_path, monkeypatch):
    # A real CloudClient instance without initialization/request; all SQLite is tmp.
    from agent_service import budget
    from agent_service.model import CloudClient
    ledger = budget.BudgetLedger(tmp_path / "offline-ledger.sqlite3")
    monkeypatch.setattr(budget, "DEFAULT_LEDGER", ledger.path)
    reservation = ledger.reserve(100, "a" * 64)
    usage = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}
    ledger.settle(reservation, 50, usage)
    client = CloudClient.__new__(CloudClient)
    client.ledger = ledger
    client.last_call = {"state": "settled", "provider": "openai", "model": "test-model",
                        "returned_model": "test-model", "reservation_id": reservation,
                        "charged_micro": 50, "usage": {**usage, "prompt_tokens_details": {"cached_tokens": 0}}}
    gateway = DevelopmentGateway(tmp_path / "not-started", request_marker=MARKER, request_text=REQUEST_TEXT)
    proof = gateway._ledger_proof(client)
    assert proof["proof_kind"] == "production" and proof["ledger_row"]["id"] == reservation
    client.last_call["charged_micro"] = 51
    with pytest.raises(GatewayError, match="gateway_shared_ledger_unproven"):
        gateway._ledger_proof(client)
    client.last_call["charged_micro"] = 50
    client.ledger = SimpleNamespace(path=tmp_path / "another-ledger")
    with pytest.raises(GatewayError, match="gateway_shared_ledger_invalid"):
        gateway._ledger_proof(client)


def test_stop_during_inflight_cloud_result_is_unknown_and_never_success(tmp_path):
    began, release = threading.Event(), threading.Event()

    class Slow(Client):
        def complete(self, *args, **kwargs):
            began.set()
            assert release.wait(3)
            assert self.options["should_stop"]()
            return super().complete(*args, **kwargs)

    with DevelopmentGateway(tmp_path / "stopping", request_marker=MARKER, request_text=REQUEST_TEXT, client_factory=Slow) as gateway:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            response = executor.submit(http, gateway, "POST", "/v1/chat/completions", request_body())
            assert began.wait(3)
            stopping = executor.submit(gateway.stop)
            assert gateway._stopped.wait(3)
            release.set()
            assert response.result()[0] == 400
            stopping.result()
    assert json.loads(gateway.receipt_path.read_text())["unknown"] is True
    assert not (gateway.evidence_root / "call-01/response.json").exists()
