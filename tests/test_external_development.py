"""Pinned external Office sources in the bounded adapter development lifecycle."""

from pathlib import Path
import json
import uuid

import pytest

from agent_service import adapter_development as development
from agent_service import assistant, gap_recovery, local_skills, office_workflow
from test_external_document_source import _complex, _fake_native


INSTRUCTION = ("请完整审计 Word 文档的全部段落、表格、位置、合并与嵌套结构，"
               "生成 Excel 与 Word 报告；静态审计，不重建原布局。")


class UnsupportedClient:
    ledger = None

    def complete(self, **kwargs):
        return {"kind": "unsupported", "reason": "尚无适配器"}


def _external_gap(tmp_path, monkeypatch):
    original = _complex(tmp_path)
    base = tmp_path / "tasks"
    monkeypatch.setattr("agent_service.external_document_source_host.native_snapshot_supervised",
                        _fake_native)
    result = assistant.run_task(INSTRUCTION, base, source_file=original,
                                client=UnsupportedClient())
    assert result["state"] == "unsupported"
    return base, Path(result["root"]), original


def test_external_proposal_and_trial_use_gap_snapshot_after_original_moves(tmp_path, monkeypatch):
    base, task, original = _external_gap(tmp_path, monkeypatch)
    store = tmp_path / "skills"
    source = development._source_reference(task, base)
    assert source["kind"] == "external_office_snapshot"
    assert set(source["source_files"]) == {"source.docx", "source.json",
                                           "native-request.json", "source-native.json"}
    assert "source_provenance" not in json.loads((task / "result.json").read_text(encoding="utf-8"))
    original.rename(tmp_path / "moved-original.docx")
    proposed = development.propose_external(task, base, store, proposer="Builder")
    proposal = proposed["proposals"][0]
    assert proposal["source_artifact"] == source
    assert proposal["actions"] == ["test"]
    forged = dict(source, artifact=str(tmp_path / "other.docx"))
    with pytest.raises(development.DevelopmentError, match="development_source_changed"):
        development.start_proposal(task, base, store, proposal["manifest"],
                                   effect=proposal["effect"], source_artifact=forged,
                                   proposer="Builder")
    digest = proposal["digest"]
    development.test(task, base, store, digest)
    development.review(task, base, store, digest, reviewer="Reviewer",
                       note="Checked bounded native source and output")

    def claimed(_root, _id, _state, mode, _digest, _candidate, trial_task,
                _base, _deadline, _execute, _publish, make_snapshot, **kwargs):
        assert mode == "trial"
        office_workflow._write_new(trial_task / "skill-request.json", {"source_retry":
            {"task_root": str(task), "token": source["gap_token"]}})
        snapshot = make_snapshot()
        assert snapshot["sha256"] == source["sha256"]
        assert (trial_task / "sources" / "source.docx").read_bytes() == (
            task / "sources" / "source.docx").read_bytes()
        assert gap_recovery.verify_prepared_origin(trial_task, base)
        return {"state": "unknown"}

    monkeypatch.setattr(local_skills, "_run_claimed", claimed)
    assert development.trial(task, base, store, digest)["state"] == "unknown"
    with pytest.raises(development.DevelopmentError, match="trial_already_claimed"):
        development.trial(task, base, store, digest)
    trial_task = Path(office_workflow._read_json(
        development._proposal_path(task, store, digest) / "trial-intent.json")["task_root"])
    expected_binding = {"task_root": str(task), "token": source["gap_token"]}
    assert development.external_trial_binding(trial_task, base, store) == expected_binding
    office_workflow._write_new(store / proposal["manifest"]["id"] /
        "development-activation.json", {"schema": 1,
            "candidate_sha256": office_workflow._hash(proposal["manifest"]),
            "implementation_sha256": local_skills.implementation_sha256(),
            "nonce": "d" * 32, "proposal_digest": digest})
    assert development.activated_external_trial(
        store, proposal["manifest"]["id"], office_workflow._hash(proposal["manifest"]),
        base) == (str(trial_task), expected_binding)
    (trial_task / "retry-origin.json").unlink()
    with pytest.raises((ValueError, OSError)):
        development._trial_state(development._proposal_path(task, store, digest),
                                 office_workflow._read_json(
                                     development._proposal_path(task, store, digest) / "proposal.json"),
                                 base, store)


@pytest.mark.parametrize("name", ["source.docx", "source.json", "native-request.json",
                                  "source-native.json"])
def test_external_evidence_tampering_blocks_proposal(tmp_path, monkeypatch, name):
    base, task, _ = _external_gap(tmp_path, monkeypatch)
    source = task / "sources" / name
    source.write_bytes(source.read_bytes() + b" ")
    with pytest.raises((ValueError, OSError)):
        development._source_reference(task, base)


def test_external_source_symlink_blocks_proposal(tmp_path, monkeypatch):
    base, task, _ = _external_gap(tmp_path, monkeypatch)
    source = task / "sources" / "source-native.json"
    elsewhere = tmp_path / "receipt.json"
    elsewhere.write_bytes(source.read_bytes())
    source.unlink()
    try:
        source.symlink_to(elsewhere)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises((ValueError, OSError)):
        development._source_reference(task, base)


def test_external_auto_proposal_versions_after_implementation_change(tmp_path, monkeypatch):
    base, task, _ = _external_gap(tmp_path, monkeypatch)
    store = tmp_path / "skills"
    first = development.propose_external(task, base, store, proposer="Builder")
    first_digest = first["proposals"][0]["digest"]
    assert development.propose_external(task, base, store, proposer="Builder")[
        "proposals"][0]["digest"] == first_digest
    monkeypatch.setattr(local_skills, "implementation_sha256", lambda: "f" * 64)
    second = development.propose_external(task, base, store, proposer="Builder")
    current = next(p for p in second["proposals"] if p.get("manifest", {}).get("version") == 2)
    assert current["digest"] != first_digest
    assert set(second["versions"]) == {first_digest, current["digest"]}


def test_external_cli_uses_pinned_gap_without_reference_file(tmp_path, monkeypatch, capsys):
    import run_jarvis_development as cli

    seen = []
    monkeypatch.setattr(development, "propose_external",
                        lambda task, base, store, *, proposer: seen.append(
                            (task, base, store, proposer)) or {"versions": []})
    task = tmp_path / ("task-" + "a" * 32)
    base, store = tmp_path / "tasks", tmp_path / "skills"
    assert cli.main(["--base", str(base), "--store", str(store), "start-external",
                     str(task), "--proposer", "Builder"]) == 0
    assert seen == [(task, base, store, "Builder")]
    assert '"ok": true' in capsys.readouterr().out


def test_live_gate_rejects_stripped_external_source_marker(tmp_path, monkeypatch):
    base, store = tmp_path / "tasks", tmp_path / "skills"
    task = base / ("task-" + uuid.uuid4().hex)
    task.mkdir(parents=True)
    version = store / "ext-word-demo" / ("a" * 64)
    version.mkdir(parents=True)
    binding = {"task_root": str(base / ("task-" + "b" * 32)), "token": "c" * 64}
    live = {"schema": 1, "candidate_sha256": "a" * 64,
            "implementation_sha256": local_skills.implementation_sha256(),
            "passed": True, "task_root": str(task), "source_retry": binding}
    office_workflow._write_new(version / "live.json", live)
    office_workflow._write_new(task / "skill-request.json", {"source_retry": binding})
    office_workflow._write_new(task / "result.json", {"state": "succeeded"})
    monkeypatch.setattr(development, "external_trial_binding", lambda *a: binding)
    monkeypatch.setattr(development, "activated_external_trial",
                        lambda *a: (str(task), binding))
    monkeypatch.setattr(local_skills, "_verify_success", lambda *a: {"state": "succeeded"})
    monkeypatch.setattr(gap_recovery, "verify_prepared_origin", lambda *a: True)
    assert local_skills._live_check(version, "a" * 64, base) == live
    local_skills._record(task / "skill-request.json", {})
    with pytest.raises(local_skills.SkillError, match="skill_live_source_changed"):
        local_skills._live_check(version, "a" * 64, base)
    local_skills._record(task / "skill-request.json", {"source_retry": binding})
    local_skills._record(version / "live.json", {k: v for k, v in live.items()
                                                   if k != "source_retry"})
    with pytest.raises(local_skills.SkillError, match="skill_live_source_changed"):
        local_skills._live_check(version, "a" * 64, base)
