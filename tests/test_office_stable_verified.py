"""Own-candidate promotion gates; synthetic proofs never stand in for live QA."""
from hashlib import sha256
import json

import pytest

from agent_service import office_edit_adapter as adapter, office_stable_release as stable
from agent_service.computer import digest, read_record, write_new

_REAL_TRIAL_STAGE = adapter._trial_stage
_REAL_ACTIVE_RECORDS = adapter._active_records


def replace(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def verified(tmp_path, monkeypatch):
    code = tmp_path / "code"
    code.mkdir()
    (code / "worker.py").write_text("def run(): return 1\n", encoding="utf-8")
    monkeypatch.setattr(adapter, "__file__", str(code / "adapter.py"))
    monkeypatch.setattr(adapter, "_SOURCES", ("worker.py",))
    def file_map():
        return {"worker.py": sha256((code / "worker.py").read_bytes()).hexdigest(),
                "../run_jarvis_edit_adapter.py": None}
    monkeypatch.setattr(adapter, "implementation_sha256", lambda: digest(file_map()))
    monkeypatch.setattr(adapter, "_manifest", lambda: {
        "schema": 1, "id": "synthetic", "implementation_sha256": digest(file_map())})
    store = tmp_path / "store"
    store.mkdir()
    root = store / digest(adapter._manifest())
    root.mkdir()
    write_new(root / "candidate.json", adapter._manifest())
    proposal = {"candidate": root.name, "proposer": "implementer"}
    offline = {"candidate": root.name, "passed": True, "fixtures": [
        {"kind": kind, "source_sha256": "a" * 64, "copy_sha256": "b" * 64}
        for kind in ("document", "spreadsheet")]}
    write_new(root / "proposal.json", proposal)
    write_new(root / "offline.json", offline)
    write_new(root / "review.json", {"candidate": root.name, "reviewer": "initial-reviewer",
        "offline_sha256": digest(offline), "proposal_sha256": digest(proposal)})
    for name in ("trial-intent.json", "trial-result.json", "trial-proof.json"):
        write_new(root / name, {"outcome": {"ok": True}, "synthetic": True})
    stage = {"complete": True, "pending": False,
             "proof": {"kinds": ["document", "spreadsheet"]}}
    active = []
    monkeypatch.setattr(adapter, "_trial_stage", lambda path: stage)
    monkeypatch.setattr(adapter, "_active_records", lambda path: active)
    # Stable-aware _gates/_activation_limit recurse; neither may be used here.
    monkeypatch.setattr(adapter, "_gates", lambda *a: pytest.fail("recursive adapter gate"))
    monkeypatch.setattr(adapter, "_activation_limit", lambda *a: pytest.fail("activation count imposed"))
    log = tmp_path / "checks.log"
    log.write_text("synthetic checks passed\n", encoding="utf-8")
    return {"store": store, "root": root, "code": code, "stage": stage,
            "active": active, "log": log}


def prepare(v):
    return stable.prepare_verified(v["store"], v["root"].name,
        proposer="release-author", authorization="Explicit release after real qualification")


def review(v, reviewer="final-independent-reviewer"):
    return stable.record_review(v["store"], v["root"].name, reviewer=reviewer,
        note="Synthetic final review", checks=[{"log_path": str(v["log"]),
        "sha256": sha256(v["log"].read_bytes()).hexdigest(), "exit_code": 0}])


def promote(v):
    prepare(v)
    review(v)
    return stable.promote(v["store"], v["root"].name)


def test_own_trial_promotes_without_three_repeated_activations(verified):
    v = verified
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in v["root"].iterdir()}
    state = promote(v)
    assert state["can_execute"] and state["used"] == 0 and state["trial_started"]
    assert stable.require_ready(v["root"])["qualification_source"] == v["root"].name
    assert prepare(v) == read_record(v["root"] / "stable-request.json")
    assert all((v["root"] / n).read_bytes() == data and (v["root"] / n).stat().st_mtime_ns == stamp
               for n, (data, stamp) in before.items())


def test_final_review_remains_separate_and_independent(verified):
    v = verified
    prepare(v)
    assert stable.status(v["root"])["blocked_reason"] == "release_not_approved"
    with pytest.raises(OSError):
        stable.promote(v["store"], v["root"].name)
    with pytest.raises(adapter.AdapterError, match="review_invalid"):
        review(v, reviewer="release-author")


@pytest.mark.parametrize("gate", ["record", "validate"])
def test_final_reviewer_must_differ_from_candidate_proposer(verified, gate):
    v = verified
    # Different release proposer does not make the implementer independent.
    prepare(v)
    if gate == "record":
        with pytest.raises(adapter.AdapterError, match="review_invalid"):
            review(v, reviewer="implementer")
        assert not (v["root"] / "stable-review.json").exists()
    else:
        review(v)
        path = v["root"] / "stable-review.json"
        record = read_record(path)
        record["reviewer"] = "implementer"
        replace(path, record)
        with pytest.raises(adapter.AdapterError, match="review_changed"):
            stable.promote(v["store"], v["root"].name)
        assert not (v["root"] / "stable-release.json").exists()


@pytest.mark.parametrize("failure", ["missing", "incomplete", "single_format", "pending"])
def test_own_native_trial_must_be_complete_dual_format(verified, failure):
    v = verified
    if failure == "missing": v["stage"].clear()
    elif failure == "incomplete": v["stage"]["complete"] = False
    elif failure == "pending": v["stage"]["pending"] = True
    else: v["stage"]["proof"]["kinds"] = ["document"]
    with pytest.raises((adapter.AdapterError, KeyError)):
        prepare(v)
    assert not (v["root"] / "stable-request.json").exists()


@pytest.mark.parametrize("part", ["offline", "review", "source", "policy", "trial"])
def test_evidence_and_implementation_are_frozen_through_release(verified, monkeypatch, part):
    v = verified
    prepare(v)
    review(v)
    if part == "source":
        (v["code"] / "worker.py").write_text("def run(): return 2\n", encoding="utf-8")
    elif part == "policy": monkeypatch.setattr(stable, "_policy_sha256", lambda: "c" * 64)
    else:
        file = "trial-proof.json" if part == "trial" else part + ".json"
        replace(v["root"] / file, {"tampered": True})
    with pytest.raises(adapter.AdapterError):
        stable.promote(v["store"], v["root"].name)


def test_existing_active_success_is_bound_without_count_requirement(verified):
    v = verified
    v["active"].append({"index": 1, "complete": True, "pending": False})
    write_new(v["root"] / "active-1-proof.json", {"synthetic": "success"})
    request = prepare(v)
    assert "active-1-proof.json" in request["source_records"]
    review(v)
    assert stable.promote(v["store"], v["root"].name)["used"] == 1


def test_pending_active_blocks_preparation_and_later_execution(verified):
    v = verified
    v["active"].append({"index": 1, "complete": False, "pending": True})
    with pytest.raises(adapter.AdapterError, match="active_pending"):
        prepare(v)
    v["active"].clear()
    promote(v)
    v["active"].append({"index": 1, "complete": False, "pending": True})
    assert stable.status(v["root"])["blocked_reason"] == "pending"
    with pytest.raises(adapter.AdapterError, match="pending"):
        stable.require_ready(v["root"])
    v["active"][0].update(complete=True, pending=False)
    assert stable.require_ready(v["root"])["used"] == 1


@pytest.mark.parametrize("before", [True, False])
def test_historical_failure_blocks_and_latches(verified, before):
    v = verified
    if not before: promote(v)
    write_new(v["root"] / "active-1-result.json", {"outcome": {
        "ok": False, "state": "unknown", "code": "unknown_effect"}})
    if before:
        with pytest.raises(adapter.AdapterError, match="source_failure"): prepare(v)
    else:
        assert stable.latch_failure(v["root"])["failed"]
        assert (v["root"] / "stable-failure.json").exists()
        with pytest.raises(adapter.AdapterError, match="failure"): stable.require_ready(v["root"])


def test_own_branch_cannot_masquerade_as_inherited_source(verified):
    v = verified
    prepare(v)
    path = v["root"] / "stable-request.json"
    value = read_record(path)
    value["source_candidate"] = "a" * 64
    replace(path, value)
    with pytest.raises(adapter.AdapterError, match="request_changed"):
        stable.status(v["root"])


@pytest.fixture
def original_readers(verified, tmp_path_factory, monkeypatch):
    """A real prepared dual-format plan with fabricated success, never native QA."""
    from test_office_edit_adapter import setup_plan
    from agent_service.computer_agent_tools import _save
    v = verified
    monkeypatch.setattr(adapter, "_trial_stage", _REAL_TRIAL_STAGE)
    monkeypatch.setattr(adapter, "_active_records", _REAL_ACTIVE_RECORDS)
    # Native-style receipt paths are long; keep this isolated Windows fixture short.
    workspace = tmp_path_factory.mktemp("sr")
    session, plan = setup_plan(workspace, both=True)
    run = session.root / "goals" / (plan["sha256"] + ".run")
    run.mkdir()
    write_new(run / "claim.json", {"approval": plan["sha256"]})
    _save(run / "environment-goal.json", plan["goal"])
    outcome = {"ok": True, "state": "verified", "code": "objective_verified",
               "engine": "observed_agent", "run": str(run), "artifacts": [],
               "attempts": [], "completed": [], "failures": []}
    write_new(run / "outcome.json", outcome)
    proof = {"plan_sha256": plan["sha256"], "run": str(run), "artifacts": [],
             "kinds": ["document", "spreadsheet"], "artifacts_sha256": digest([]),
             "evidence_sha256": "a" * 64}
    replace(v["root"] / "trial-intent.json", {"candidate": v["root"].name,
        "plan_sha256": plan["sha256"], "session_root": str(session.root)})
    replace(v["root"] / "trial-proof.json", proof)
    replace(v["root"] / "trial-result.json", {
        "plan_sha256": plan["sha256"], "outcome": outcome, "proof": proof})
    return {**v, "session": session, "plan": plan, "run": run,
            "workspace": workspace, "outcome": outcome, "proof": proof}


def test_original_readers_reject_self_reported_native_success(original_readers):
    v = original_readers
    assert adapter._trial_stage is _REAL_TRIAL_STAGE
    assert adapter._active_records is _REAL_ACTIVE_RECORDS
    # Real plan/claim/outcome envelopes cannot replace native action receipts.
    with pytest.raises((OSError, ValueError)) as rejected:
        prepare(v)
    frames = {entry.name for entry in rejected.traceback}
    assert {"_trial_stage", "_proof", "_verified", "_inspect"} <= frames
    assert not (v["root"] / "stable-request.json").exists()


def test_original_reader_rejects_forged_trial_identity(original_readers):
    v = original_readers
    intent = read_record(v["root"] / "trial-intent.json")
    intent["candidate"] = "b" * 64
    replace(v["root"] / "trial-intent.json", intent)
    with pytest.raises(adapter.AdapterError, match="records_changed"):
        prepare(v)
    assert not (v["root"] / "stable-request.json").exists()


def test_original_reader_rechecks_actual_plan_bytes(original_readers):
    v = original_readers
    plan = dict(v["plan"], instruction="changed after preview")
    replace(v["run"].with_suffix(".json"), plan)
    with pytest.raises(adapter.AdapterError, match="plan_changed"):
        prepare(v)
    assert not (v["root"] / "stable-request.json").exists()


def test_original_reader_rechecks_actual_source_bytes(original_readers):
    v = original_readers
    source = v["workspace"] / "input.xlsx"
    source.write_bytes(source.read_bytes() + b"changed after preview")
    with pytest.raises(ValueError, match="edit_source_changed"):
        prepare(v)
    assert not (v["root"] / "stable-request.json").exists()


def test_original_reader_rejects_rewritten_failed_production_outcome(original_readers):
    v = original_readers
    replace(v["run"] / "outcome.json", {
        "ok": False, "state": "unknown", "code": "native_failed", "run": str(v["run"])})
    # The adapter's still-successful result must match the real durable outcome.
    with pytest.raises(adapter.AdapterError, match="records_changed"):
        prepare(v)
    assert not (v["root"] / "stable-request.json").exists()


def test_original_reader_rejects_rehashed_artifact_without_native_chain(original_readers):
    v = original_readers
    artifact = v["workspace"] / "fabricated.xlsx"
    artifact.write_bytes((v["workspace"] / "input.xlsx").read_bytes() + b"tampered result")
    artifacts = [{"kind": "spreadsheet", "path": str(artifact),
                  "sha256": sha256(artifact.read_bytes()).hexdigest(), "provenance": "office_edit"}]
    outcome = dict(v["outcome"], artifacts=artifacts)
    proof = dict(v["proof"], artifacts=artifacts, artifacts_sha256=digest(artifacts))
    replace(v["run"] / "outcome.json", outcome)
    replace(v["root"] / "trial-proof.json", proof)
    replace(v["root"] / "trial-result.json", {
        "plan_sha256": v["plan"]["sha256"], "outcome": outcome, "proof": proof})
    # Consistently recomputing public hashes cannot grant native qualification.
    with pytest.raises((OSError, ValueError)) as rejected:
        prepare(v)
    frames = {entry.name for entry in rejected.traceback}
    assert {"_trial_stage", "_proof", "_verified", "_inspect"} <= frames
    assert not (v["root"] / "stable-request.json").exists()
