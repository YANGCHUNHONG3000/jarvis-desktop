"""Synthetic promotion fixtures; no native UI, model calls, or real user paths."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

import pytest

from agent_service import office_edit_adapter as adapter
from agent_service import office_stable_release as stable
from agent_service.computer import digest, read_record, write_new


def _bytes_sha(path):
    return sha256(path.read_bytes()).hexdigest()


def _replace_record(path, value):
    import json
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def promotion(tmp_path, monkeypatch):
    code = tmp_path / "agent_service"
    code.mkdir()
    controls = {}
    for name, functions in stable._CONTROL.items():
        lines = []
        top = sorted(f for f in functions if "." not in f)
        for function in top:
            lines.append(f"def {function}(value=None):\n    return 'old'\n")
        classes = sorted({f.split(".")[0] for f in functions if "." in f})
        for cls in classes:
            lines.append(f"class {cls}:\n")
            for function in sorted(f.split(".")[1] for f in functions if f.startswith(cls + ".")):
                lines.append(f"    def {function}(self):\n        return 'old'\n")
        controls[name] = "\n".join(lines)
        (code / name).write_bytes(controls[name].replace("'old'", "'new'").encode())
    (code / "worker.py").write_bytes(b"def run():\n    return 1\n")
    names = (*controls, "worker.py")
    monkeypatch.setattr(adapter, "__file__", str(code / "office_edit_adapter.py"))
    monkeypatch.setattr(adapter, "_SOURCES", names)

    def files():
        return {**{name: _bytes_sha(code / name) for name in names},
                "../run_jarvis_edit_adapter.py": None}

    old_files = files()
    for name, text in controls.items():
        old_files[name] = sha256(text.encode()).hexdigest()

    def manifest(file_map):
        return {"schema": 1, "id": "synthetic-office", "contract": "copied_docx_xlsx",
                "implementation_sha256": digest(file_map), "kinds": ["document", "spreadsheet"]}

    monkeypatch.setattr(adapter, "implementation_sha256", lambda: digest(files()))
    monkeypatch.setattr(adapter, "_manifest", lambda: manifest(files()))
    old_manifest = manifest(old_files)
    new_manifest = manifest(files())
    store = tmp_path / "adapters"
    store.mkdir()
    old_root = store / digest(old_manifest)
    root = store / digest(new_manifest)
    old_root.mkdir()
    root.mkdir()
    write_new(old_root / "candidate.json", old_manifest)
    write_new(old_root / "offline.json", {"synthetic": True})
    write_new(old_root / "review.json", {"synthetic": True})
    write_new(root / "candidate.json", new_manifest)
    write_new(root / "proposal.json", {"proposer": "author"})
    old_active = [{"index": n, "complete": True, "pending": False} for n in range(1, 4)]
    current_active = []
    seen = []

    def gates(checked):
        seen.append(("gates", checked))
        assert checked == old_root

    def trial(checked):
        seen.append(("trial", checked))
        return {"complete": True, "proof": {"kinds": ["document", "spreadsheet"]}} if checked == old_root else None

    monkeypatch.setattr(adapter, "_gates", gates)
    monkeypatch.setattr(adapter, "_trial_stage", trial)
    monkeypatch.setattr(adapter, "_activation_limit", lambda checked: 3)
    monkeypatch.setattr(adapter, "_active_records", lambda checked: old_active if checked == old_root else current_active)
    log = tmp_path / "targeted-tests.log"
    log.write_text("synthetic targeted tests passed\n", encoding="utf-8")
    return {"store": store, "root": root, "old_root": old_root, "code": code,
            "source_files": old_files, "source_controls": controls, "active": current_active,
            "old_active": old_active, "seen": seen, "log": log}


def _prepare(p):
    return stable.prepare(p["store"], p["root"].name, source_candidate=p["old_root"].name,
                          source_files=p["source_files"], source_controls=p["source_controls"],
                          proposer="author", authorization="Explicit synthetic test authorization")


def _review(p, **kwargs):
    return stable.record_review(p["store"], p["root"].name, reviewer="independent", note="reviewed",
                                checks=[{"log_path": str(p["log"]), "sha256": _bytes_sha(p["log"]),
                                         "exit_code": 0}], **kwargs)


def _release(p):
    _prepare(p)
    _review(p)
    return stable.promote(p["store"], p["root"].name)


def test_explicit_promotion_keeps_old_bytes_and_does_not_invent_trial(promotion):
    p = promotion
    before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in p["old_root"].iterdir()}
    _release(p)
    state = stable.require_ready(p["root"], [])
    assert state["mode"] == "stable" and state["can_execute"]
    assert state["remaining"] is None and state["enabled_total"] is None
    assert state["qualification_source"] == p["old_root"].name
    assert not (p["root"] / "trial-proof.json").exists()
    assert before == {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in p["old_root"].iterdir()}
    assert ("gates", p["old_root"]) in p["seen"]
    assert ("trial", p["old_root"]) in p["seen"]


def test_request_without_review_blocks_new_execution(promotion):
    p = promotion
    assert stable.status(p["root"]) is None
    _prepare(p)
    assert stable.is_stable(p["root"])
    assert stable.status(p["root"])["blocked_reason"] == "release_not_approved"
    with pytest.raises(adapter.AdapterError, match="release_not_approved"):
        stable.require_ready(p["root"])
    with pytest.raises((OSError, ValueError)):
        stable.promote(p["store"], p["root"].name)


def test_orphan_stable_record_never_falls_back_to_legacy(promotion):
    p = promotion
    write_new(p["root"] / "stable-orphan.json", {})
    assert stable.is_stable(p["root"])
    with pytest.raises((OSError, ValueError)):
        stable.status(p["root"])


def test_orphan_record_also_revokes_an_existing_release(promotion):
    p = promotion
    _release(p)
    write_new(p["root"] / "stable-unapproved.json", {})
    with pytest.raises(adapter.AdapterError, match="orphan_record"):
        stable.status(p["root"])


@pytest.mark.parametrize("part", ["executor", "constant", "signature", "import", "unreviewed_function"])
def test_only_exact_control_bodies_can_inherit(promotion, part):
    p = promotion
    if part == "executor":
        path = p["code"] / "worker.py"
        path.write_bytes(b"def run():\n    return 2\n")
    else:
        path = p["code"] / "office_edit_adapter.py"
        value = path.read_text()
        if part == "constant":
            value += "\nALLOW_ARBITRARY_NATIVE = True\n"
        elif part == "signature":
            value = value.replace("def execute(value=None)", "def execute(value=True)")
        elif part == "import":
            value += "\nimport subprocess\n"
        else:
            value += "\ndef _run():\n    return 2\n"
        path.write_text(value)
    # Re-key the new candidate so this test reaches compatibility rather than
    # merely failing the current implementation manifest check.
    manifest = adapter._manifest()
    new_root = p["store"] / digest(manifest)
    new_root.mkdir()
    write_new(new_root / "candidate.json", manifest)
    p["root"] = new_root
    with pytest.raises(adapter.AdapterError, match="executor_changed"):
        _prepare(p)


def test_forged_old_text_must_match_historical_file_hash(promotion):
    p = promotion
    p["source_controls"]["office_edit_adapter.py"] += "\n# forged\n"
    with pytest.raises(adapter.AdapterError, match="control_source_changed"):
        _prepare(p)


def test_forged_source_map_must_match_historical_manifest(promotion):
    p = promotion
    p["source_files"]["worker.py"] = "0" * 64
    with pytest.raises(adapter.AdapterError, match="source_files_changed"):
        _prepare(p)


def test_old_pending_or_missing_active_proof_blocks_promotion(promotion):
    p = promotion
    p["old_active"][-1].update(complete=False, pending=True)
    with pytest.raises(adapter.AdapterError, match="active_required"):
        _prepare(p)


def test_old_evidence_change_revokes_release(promotion):
    p = promotion
    _release(p)
    _replace_record(p["old_root"] / "review.json", {"synthetic": "changed"})
    with pytest.raises(adapter.AdapterError, match="source_evidence_changed"):
        stable.status(p["root"])


def test_test_log_change_revokes_release(promotion):
    p = promotion
    _release(p)
    p["log"].write_text("different tests\n")
    with pytest.raises(adapter.AdapterError, match="checks_changed"):
        stable.status(p["root"])


def test_independent_reviewer_and_successful_checks_required(promotion):
    p = promotion
    _prepare(p)
    with pytest.raises(adapter.AdapterError, match="review_invalid"):
        stable.record_review(p["store"], p["root"].name, reviewer="author", note="review", checks=[{}])
    with pytest.raises(adapter.AdapterError, match="checks_required"):
        stable.record_review(p["store"], p["root"].name, reviewer="independent", note="review",
                             checks=[{"log_path": str(p["log"]), "sha256": _bytes_sha(p["log"]), "exit_code": 1}])


def test_formal_runs_have_no_three_use_limit_but_pending_blocks(promotion):
    p = promotion
    _release(p)
    p["active"].extend({"index": i, "complete": True, "pending": False} for i in range(1, 8))
    assert stable.require_ready(p["root"], p["active"])["used"] == 7
    p["active"].append({"index": 8, "complete": False, "pending": True})
    assert stable.status(p["root"], p["active"])["blocked_reason"] == "pending"
    with pytest.raises(adapter.AdapterError, match="stable_pending"):
        stable.require_ready(p["root"], p["active"])


@pytest.mark.parametrize("code,state,failures", [
    ("agent_office_failed", "stopped", []), ("agent_paused", "unknown", []),
    ("agent_paused", "partial", ["native_failed"]),
])
def test_failure_remains_after_safe_resume_and_restart(promotion, code, state, failures):
    p = promotion
    _release(p)
    write_new(p["root"] / "active-1-result.json", {"outcome": {
        "ok": False, "state": state, "code": code, "failures": failures}})
    assert stable.status(p["root"])["blocked_reason"] == "failure"
    stable.latch_failure(p["root"])
    saved = read_record(p["root"] / "stable-failure.json")
    write_new(p["root"] / "active-1-resume-1-result.json", {"outcome": {"ok": True}})
    assert stable.status(p["root"])["failed"]
    assert read_record(p["root"] / "stable-failure.json") == saved
    with pytest.raises(adapter.AdapterError, match="stable_failure"):
        stable.require_ready(p["root"])


@pytest.mark.parametrize("code", ["agent_paused", "goal_cancelled"])
def test_safe_pause_is_pending_without_failure_latch(promotion, code):
    p = promotion
    _release(p)
    write_new(p["root"] / "active-1-result.json", {"outcome": {
        "ok": False, "state": "partial", "code": code, "attempts": [], "failures": []}})
    p["active"].append({"index": 1, "pending": True, "complete": False})
    assert stable.status(p["root"])["blocked_reason"] == "pending"
    stable.latch_failure(p["root"])
    assert not (p["root"] / "stable-failure.json").exists()


def test_terminal_failure_before_adapter_receipt_blocks_on_restart(promotion, tmp_path):
    p = promotion
    _release(p)
    session = tmp_path / "sessions" / "synthetic-session"
    run = session / "goals" / ("a" * 64 + ".run")
    run.mkdir(parents=True)
    write_new(run / "outcome.json", {"ok": False, "state": "stopped", "code": "agent_failed", "run": str(run)})
    write_new(p["root"] / "active-1-intent.json", {"candidate": p["root"].name,
              "session_root": str(session), "plan_sha256": "a" * 64})
    p["active"].append({"index": 1, "pending": True, "complete": False})
    assert stable.status(p["root"])["blocked_reason"] == "failure"
    stable.latch_failure(p["root"])
    assert (p["root"] / "stable-failure.json").exists()


def test_policy_change_revokes_release(promotion, monkeypatch):
    p = promotion
    _release(p)
    monkeypatch.setattr(stable, "_policy_sha256", lambda: "0" * 64)
    with pytest.raises(adapter.AdapterError, match="implementation_changed"):
        stable.status(p["root"])


def test_deleted_failure_record_cannot_clear_persistent_latch(promotion):
    p = promotion
    _release(p)
    path = p["root"] / "active-1-result.json"
    write_new(path, {"outcome": {"ok": False, "state": "unknown", "code": "agent_failed"}})
    stable.latch_failure(p["root"])
    # Mutate this synthetic receipt to model deletion/corruption without deleting
    # any user's history. The stored latch must fail closed.
    _replace_record(path, {"outcome": {"ok": True}})
    with pytest.raises(adapter.AdapterError, match="failure_latch_changed"):
        stable.status(p["root"])


def test_original_native_proof_reader_is_not_bypassed(tmp_path):
    root = tmp_path / ("a" * 64)
    root.mkdir()
    with pytest.raises((OSError, ValueError)):
        stable._qualification(root)


def test_duplicate_control_function_is_rejected():
    with pytest.raises(adapter.AdapterError, match="control_ambiguous"):
        stable._masked_ast("def execute():\n    pass\ndef execute():\n    pass\n", {"execute"})
