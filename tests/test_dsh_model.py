"""Offline one-turn DSH bridge: accounting proof, bounds and no replay."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import time

import pytest

from agent_service.dsh_model import DSHModel, DSHModelError
from agent_service import openai_profile


def request(request_id="model-1", **changes):
    return {"request_id": request_id, "provider": "jarvis", "model": openai_profile.MODEL,
            "messages": [{"role": "user", "content": "读取窗口。"}],
            "tools": [{"name": "desktop_observe", "description": "Read a window",
                       "parameters": {"type": "object"}}], **changes}


class Client:
    def __init__(self, result=None, *, error=False, proof=None):
        self.calls = []
        self.result = {"type": "text", "text": "完成"} if result is None else result
        self.error = error
        self.last_call = None
        self.proof = proof

    def complete(self, system, user, *, max_tokens):
        self.calls.append((system, user, max_tokens))
        self.last_call = {"state": "settled", "provider": "openai", "model": openai_profile.MODEL,
                          "returned_model": openai_profile.MODEL, "reservation_id": "offline-test",
                          "charged_micro": 180, "usage": {"prompt_tokens": 2,
                          "completion_tokens": 2, "total_tokens": 4}}
        if self.proof:
            self.last_call.update(self.proof)
        if self.error:
            self.last_call["state"] = "pending"
            raise RuntimeError("secret prompt must not escape")
        return self.result


def test_transcript_tool_schema_and_proof_are_retained_without_loop(tmp_path):
    turn = {"type": "tool_call", "id": "call-1", "name": "desktop_observe", "arguments": {"hwnd": 12}}
    client = Client(turn)
    bridge = DSHModel(tmp_path / "job", client)
    body = request(messages=[{"role": "user", "content": "观察"},
                             {"role": "assistant", "content": [{"type": "tool-call", "id": "old"}]},
                             {"role": "tool", "content": [{"result": {"visible": True}}]}])
    response = bridge.complete(body)
    assert response["turn"] == turn and len(client.calls) == 1
    system, user, maximum = client.calls[0]
    assert "exactly one JSON" in system and maximum == 1024
    assert json.loads(user) == {"messages": body["messages"], "tools": body["tools"]}
    assert response["usage"]["total_tokens"] == 4
    assert response["receipt"]["proof_kind"] == "test_double"
    root = bridge.evidence_root
    proof = json.loads((root / "call-01/result.json").read_text())
    assert proof["last_call"]["reservation_id"] == "offline-test"
    assert proof["state"] == "completed"
    assert json.loads((root / "started.json").read_text())["automatic_tasks"] is False


@pytest.mark.parametrize("changes", [
    {"provider": "openai"}, {"model": "other"}, {"request_id": "../bad"},
    {"messages": []}, {"messages": ["text"]}, {"tools": {}},
    {"tools": [{"name": "duplicate"}, {"name": "duplicate"}]},
    {"tools": [{"name": "../bad"}]}, {"tools": [{"name": "x", "n": float("nan")}]},
    {"messages": [{"content": "x" * 48000}]}, {"messages": [{"text": "\ud800"}]},
    {"messages": [{}] * 129}, {"max_tokens": 5}, {"url": "https://example.test"},
])
def test_invalid_requests_do_not_claim_or_call(tmp_path, changes):
    client = Client()
    bridge = DSHModel(tmp_path / "job", client)
    with pytest.raises(DSHModelError):
        bridge.complete(request(**changes))
    assert not client.calls and not list(bridge.evidence_root.glob("call-*"))


@pytest.mark.parametrize("turn", [
    {"type": "text", "text": ""}, {"type": "text", "text": "ok", "extra": True},
    {"type": "tool_call", "id": "call-1", "name": "undeclared", "arguments": {}},
    {"type": "tool_call", "id": "call-1", "name": "desktop_observe", "arguments": []},
    {"type": "tool_call", "id": "../bad", "name": "desktop_observe", "arguments": {}},
    {"type": "tool_call", "id": "ok", "name": "desktop_observe", "arguments": {"x": float("inf")}},
    {"type": "parallel_tool_calls", "calls": []}, [],
])
def test_invalid_paid_turn_never_retries_and_blocks_new_ids(tmp_path, turn):
    client = Client(turn)
    bridge = DSHModel(tmp_path / "job", client)
    for body in [request(), request(), request("new-id")]:
        with pytest.raises(DSHModelError, match="dsh_model_unknown_no_replay"):
            bridge.complete(body)
    assert len(client.calls) == 1
    assert (bridge.evidence_root / "call-01/unknown.json").exists()


@pytest.mark.parametrize("proof", [{"state": "pending"}, {"returned_model": "other"},
                                     {"model": "other", "returned_model": "other"},
                                     {"usage": {}}, {"usage": {"prompt_tokens": True,
                                      "completion_tokens": 0, "total_tokens": 1}}])
def test_unproven_accounting_blocks_job(tmp_path, proof):
    client = Client(proof=proof)
    bridge = DSHModel(tmp_path / "job", client)
    with pytest.raises(DSHModelError, match="unknown_no_replay"):
        bridge.complete(request())
    assert len(client.calls) == 1


def test_network_error_is_safe_unknown_and_cannot_reopen_root(tmp_path):
    client = Client(error=True)
    root = tmp_path / "job"
    bridge = DSHModel(root, client)
    for body in [request(), request("changed-id")]:
        with pytest.raises(DSHModelError, match="^dsh_model_unknown_no_replay$"):
            bridge.complete(body)
    assert len(client.calls) == 1
    assert "secret" not in (root / "call-01/unknown.json").read_text()
    with pytest.raises(FileExistsError):
        DSHModel(root, client)
    assert len(client.calls) == 1


def test_concurrent_duplicate_ids_return_exact_immutable_response(tmp_path):
    client = Client()
    bridge = DSHModel(tmp_path / "job", client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: bridge.complete(request()), range(4)))
    assert all(response == responses[0] for response in responses)
    assert len(client.calls) == 1
    with pytest.raises(DSHModelError, match="request_id_changed"):
        bridge.complete(request(messages=[{"role": "user", "content": "changed"}]))
    assert len(client.calls) == 1


def test_changed_cached_response_blocks_job(tmp_path):
    client = Client()
    bridge = DSHModel(tmp_path / "job", client)
    bridge.complete(request())
    (bridge.evidence_root / "call-01/response.json").write_text("{}")
    with pytest.raises(DSHModelError, match="response_changed"):
        bridge.complete(request())
    with pytest.raises(DSHModelError, match="unknown_no_replay"):
        bridge.complete(request("next"))
    assert len(client.calls) == 1


def test_persistent_eight_call_limit(tmp_path):
    client = Client()
    bridge = DSHModel(tmp_path / "job", client)
    for index in range(8):
        bridge.complete(request("model-%d" % index))
    with pytest.raises(DSHModelError, match="call_limit"):
        bridge.complete(request("model-9"))
    assert len(client.calls) == len(list(bridge.evidence_root.glob("call-*/intent.json"))) == 8
    bridge.complete(request("model-0"))
    assert len(client.calls) == 8


def test_stop_and_deadline_have_zero_calls(tmp_path):
    client = Client()
    for name, options in [("stop", {"should_stop": lambda: True}),
                          ("deadline", {"deadline": time.monotonic() - 1})]:
        bridge = DSHModel(tmp_path / name, client, **options)
        with pytest.raises(DSHModelError, match="stopped"):
            bridge.complete(request())
    assert not client.calls


@pytest.mark.parametrize("options", [{"max_model_calls": 9}, {"max_model_calls": True},
                                       {"max_tokens": 0}, {"deadline": float("nan")}])
def test_invalid_local_limits_before_root_claim(tmp_path, options):
    with pytest.raises(DSHModelError):
        DSHModel(tmp_path / "job", Client(), **options)
    assert not (tmp_path / "job").exists()


def test_real_client_shared_sqlite_proof_preserves_hold_and_usage_details(tmp_path, monkeypatch):
    from types import MethodType
    from agent_service import budget, model_policy
    from agent_service.model import CloudClient
    ledger = budget.BudgetLedger(tmp_path / "ledger.sqlite3")
    monkeypatch.setattr(budget, "DEFAULT_LEDGER", ledger.path)
    permit = {"provider": "openai", "model": openai_profile.MODEL,
              "authorized": True, "timezone": "America/New_York", "budget_mode": "unlimited",
              "daily_limit_cny": None, "rolling_limit_cny": None}
    monkeypatch.setattr(model_policy, "read_permission", lambda: dict(permit))
    hold = ledger.reserve(12, "prior-unknown")
    client = CloudClient.__new__(CloudClient)
    client.ledger, client.permission_path, client.key_path = ledger, model_policy.PERMISSION, None
    calls = []

    def complete(self, system, user, *, max_tokens):
        calls.append(user)
        reservation = ledger.reserve(180, "offline-dsh-request")
        usage = {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}
        ledger.settle(reservation, 180, usage)
        self.last_call = {"state": "settled", "provider": "openai", "model": openai_profile.MODEL,
            "returned_model": openai_profile.MODEL, "reservation_id": reservation,
            "charged_micro": 180, "usage": {**usage, "prompt_tokens_details": {"cached_tokens": 1}}}
        return {"type": "text", "text": "ok"}

    client.complete = MethodType(complete, client)
    bridge = DSHModel(tmp_path / "job", client)
    response = bridge.complete(request())
    assert response["receipt"]["proof_kind"] == "production"
    assert response["usage"]["prompt_tokens_details"]["cached_tokens"] == 1
    proof = json.loads((bridge.evidence_root / "call-01/result.json").read_text())
    assert proof["ledger_row"]["charge_micro"] == 180
    with sqlite3.connect(ledger.path) as db:
        assert db.execute("SELECT charge_micro FROM reservations WHERE id=?", (hold,)).fetchone()[0] is None
    permit["other_config"] = "changed"
    with pytest.raises(DSHModelError, match="configuration_changed"):
        bridge.complete(request("new-id"))
    assert len(calls) == 1


def test_cancel_after_settlement_blocks_response_without_losing_accounting(tmp_path):
    stopped = [False]

    class CancelClient(Client):
        def complete(self, *args, **kwargs):
            result = super().complete(*args, **kwargs)
            stopped[0] = True
            return result

    client = CancelClient()
    bridge = DSHModel(tmp_path / "job", client, should_stop=lambda: stopped[0])
    with pytest.raises(DSHModelError, match="unknown_no_replay"):
        bridge.complete(request())
    assert not (bridge.evidence_root / "call-01/response.json").exists()
    unknown = json.loads((bridge.evidence_root / "call-01/unknown.json").read_text())
    assert unknown["last_call"]["state"] == "settled"
    assert unknown["last_call"]["charged_micro"] == 180
