"""Append-only promotion of independently qualified Office edit implementations.

Promotion uses either the candidate's own native qualification or explicit
inheritance. Only reviewed control-plane edits may inherit an old native trial.
No function in this module dispatches a model, native action, or background task.
"""
import ast
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re

from .computer import digest, read_record, safe_root, write_new


_SHA = re.compile(r"[0-9a-f]{64}\Z")
_CONTROL = {
    "office_edit_adapter.py": {
        "_gates", "_activation_limit", "prepare_adoption",
        "adopt", "execute", "status", "prepare_resume", "resume", "reconcile",
        "activate", "offline", "record_review", "trial",
    },
    "office_edit_adapter_panel.py": {"describe_state", "open_panel"},
    "computer_goal_panel.py": {"GoalPanel.execute"},
}
_POLICY = "office_stable_release.py"
_SAFE_STOPS = {"agent_paused", "goal_cancelled"}
_INFORMATION_SOURCE = '6f5a670ddaaad0f2a05b50cca5d73757d4dc55b508163eb765bfab3a81fd030f'
_INFORMATION_TASK_PAIR = (
    '4884c884ecb7cbe61d188ea5a3328ad98f5ee75a48192b0f2f1800e399bcb0d2',
    '3b66e51e3510c7d1d18704dfc12cf76da76faf8b12b2a83daddd173d1a564fc9')
# §170 removes duplicate read-only observations while retaining all identity,
# action and result gates. Only this reviewed final byte pair may reuse the
# same original native qualification; no other implementation file may change.
_OBSERVATION_TASK_PAIR = (
    '4884c884ecb7cbe61d188ea5a3328ad98f5ee75a48192b0f2f1800e399bcb0d2',
    'eb6cdf421a2ff07e51a35500b2bb5243356fec0ee37cb920970e686ed3424fab')
# §180 consumes the proof-bound ordinary action after-state once; the final
# native recheck and all Office dispatch/qualification gates remain unchanged.
_POSTCONDITION_TASK_PAIR = (
    '4884c884ecb7cbe61d188ea5a3328ad98f5ee75a48192b0f2f1800e399bcb0d2',
    'e3bea0545b08ff72eecc16df224ce096a89bc3e6210b8e3a45e68de2edfece85')
# §181 accepts the observed Word owner-file alias without weakening content or
# receipt checks. Inheritance is bound to this pair AND the §180 task pair.
_WORD_OWNER_RECOVERY_PAIR = (
    '72da2205ed256b492ce95d9b2c266dcf07bc5f789187aebb6876930d374e3b0a',
    'fa484ada902b2bda7d9ce6dd9374ce5c912148120fc20f6294659f74c80c5678')
_INFORMATION_SOURCE_POLICY = '7a1cde99436e0bceeace64047828a54da7727c35400a40f57ed41fcb7531eb8a'


def _adapter():
    from . import office_edit_adapter
    return office_edit_adapter


def _require(condition, code):
    if not condition:
        raise _adapter().AdapterError("edit_adapter_stable_" + code)


def _sha(path):
    path = safe_root(path)
    _require(path.is_file(), "file_missing")
    return sha256(path.read_bytes()).hexdigest()


def implementation_files():
    """The exact current file map consumed by the existing candidate manifest."""
    adapter = _adapter()
    base = Path(adapter.__file__).resolve().parent
    result = {name: _sha(base / name) for name in adapter._SOURCES}
    cli = base.parent / "run_jarvis_edit_adapter.py"
    result["../run_jarvis_edit_adapter.py"] = _sha(cli) if cli.exists() else None
    _require(digest(result) == adapter.implementation_sha256(), "implementation_changed")
    return result


def _policy_sha256():
    return _sha(Path(__file__))


def _masked_ast(text, allowed):
    """Mask only function bodies; preserve signatures, decorators and all imports."""
    _require(type(text) is str, "control_invalid")
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, TypeError) as exc:
        raise _adapter().AdapterError("edit_adapter_stable_control_invalid") from exc

    class Mask(ast.NodeTransformer):
        def __init__(self):
            self.classes = []
            self.seen = set()

        def visit_ClassDef(self, node):
            self.classes.append(node.name)
            self.generic_visit(node)
            self.classes.pop()
            return node

        def visit_FunctionDef(self, node):
            name = ".".join([*self.classes, node.name])
            if name in allowed:
                _require(name not in self.seen, "control_ambiguous")
                self.seen.add(name)
                node.body = []
                return node
            return self.generic_visit(node)

        visit_AsyncFunctionDef = visit_FunctionDef

    mask = Mask()
    tree = mask.visit(tree)
    _require(mask.seen == set(allowed), "control_missing")
    return ast.dump(tree, include_attributes=False)


def _identity(store, candidate):
    adapter = _adapter()
    _require(type(candidate) is str and _SHA.fullmatch(candidate), "identity_invalid")
    base = safe_root(store)
    root = safe_root(base / candidate)
    _require(root.parent == base and root.is_dir(), "identity_invalid")
    manifest = read_record(root / "candidate.json")
    _require(type(manifest) is dict and digest(manifest) == candidate, "identity_changed")
    _require(manifest == adapter._manifest(), "implementation_changed")
    return root, manifest


def _source_identity(store, candidate):
    _require(type(candidate) is str and _SHA.fullmatch(candidate), "source_invalid")
    base = safe_root(store)
    root = safe_root(base / candidate)
    _require(root.parent == base and root.is_dir(), "source_invalid")
    manifest = read_record(root / "candidate.json")
    current = _adapter()._manifest()
    _require(type(manifest) is dict and digest(manifest) == candidate,
             "source_changed")
    _require(set(manifest) == set(current)
             and all(manifest[k] == current[k] for k in current if k != "implementation_sha256")
             and _SHA.fullmatch(str(manifest.get("implementation_sha256"))), "source_scope_changed")
    return root, manifest


def _compatibility(source_manifest, source_files, source_controls):
    """Authenticate old source text before comparing permitted AST differences."""
    current = implementation_files()
    _require(type(source_files) is dict and set(source_files) == set(current), "source_files_changed")
    _require(digest(source_files) == source_manifest["implementation_sha256"], "source_files_changed")
    _require(type(source_controls) is dict and set(source_controls) == set(_CONTROL),
             "control_invalid")
    audited_windows_only = (digest(source_manifest) == _INFORMATION_SOURCE
        and (source_files.get('windows_task.py'), current.get('windows_task.py'))
        in (_INFORMATION_TASK_PAIR, _OBSERVATION_TASK_PAIR, _POSTCONDITION_TASK_PAIR))
    audited_owner = (digest(source_manifest) == _INFORMATION_SOURCE
        and (source_files.get('windows_task.py'), current.get('windows_task.py')) == _POSTCONDITION_TASK_PAIR
        and (source_files.get('interaction_recovery.py'), current.get('interaction_recovery.py')) == _WORD_OWNER_RECOVERY_PAIR)
    audited = ({'windows_task.py', 'interaction_recovery.py'} if audited_owner else
               {'windows_task.py'} if audited_windows_only else set())
    if audited:
        # Only these exact reviewed byte pairs may differ; every other dependency
        # remains identical. No function masking or candidate rekeying is added.
        _require(all(source_files[name] == value for name, value in current.items()
                     if name not in audited), 'executor_changed')
    base = Path(_adapter().__file__).resolve().parent
    for name, old_sha in source_files.items():
        _require(old_sha is None or type(old_sha) is str and _SHA.fullmatch(old_sha),
                 "source_files_changed")
        if name in audited:
            continue
        if name not in _CONTROL:
            _require(old_sha == current[name], "executor_changed")
            continue
        text = source_controls[name]
        _require(type(text) is str and sha256(text.encode("utf-8")).hexdigest() == old_sha,
                 "control_source_changed")
        now = (base / name).read_bytes().decode("utf-8-sig")
        # utf-8-sig decoding is only for parsing; old bytes must match their
        # historical SHA exactly, including a possible BOM and CRLF.
        _require(_masked_ast(text.lstrip("\ufeff"), _CONTROL[name])
                 == _masked_ast(now, _CONTROL[name]), "executor_changed")
    return current


def _unsafe(outcome):
    _require(type(outcome) is dict and type(outcome.get("ok")) is bool, "result_changed")
    if outcome["ok"] is True:
        return False
    attempts = outcome.get("attempts", [])
    _require(type(attempts) is list, "result_changed")
    failed_attempt = any(type(item) is not dict or type(item.get("result")) is not dict
                         or item["result"].get("ok") is not True for item in attempts)
    return (outcome.get("state") == "unknown" or outcome.get("code") not in _SAFE_STOPS
            or bool(outcome.get("failures")) or failed_attempt)


def _failed_results(root):
    failures = []
    for path in sorted(root.iterdir()):
        if not re.fullmatch(r"(?:trial|active-[1-9][0-9]*)(?:-resume-[1-9][0-9]*)?-result\.json",
                            path.name):
            continue
        result = read_record(path)
        outcome = result.get("outcome") if type(result) is dict else None
        if _unsafe(outcome):
            failures.append({"file": path.name, "sha256": digest(result)})
    # A process can stop after the terminal production outcome is durable but
    # before the adapter result is written. Read those outcomes as well.
    for path in sorted(root.iterdir()):
        if not re.fullmatch(r"active-[1-9][0-9]*(?:-resume-[1-9][0-9]*)?-intent\.json", path.name):
            continue
        intent = read_record(path)
        initial = read_record(root / (path.name.split("-resume-")[0] + "-intent.json")) if "-resume-" in path.name else intent
        session = safe_root(initial["session_root"])
        plan_sha = intent.get("plan_sha256")
        _require(type(plan_sha) is str and _SHA.fullmatch(plan_sha), "result_changed")
        outcome_path = session / "goals" / (plan_sha + ".run") / "outcome.json"
        if outcome_path.exists():
            outcome = read_record(outcome_path)
            _require(outcome.get("run") == str(outcome_path.parent), "result_changed")
            if _unsafe(outcome):
                failures.append({"file": str(outcome_path), "sha256": digest(outcome)})
    return failures


def _qualification(root):
    """Use the original native-proof readers without impersonating _candidate."""
    adapter = _adapter()
    if is_stable(root):
        return _information_source_qualification(root)
    _require(not is_stable(root), "source_not_legacy")
    adapter._gates(root)
    trial = adapter._trial_stage(root)
    _require(trial is not None and trial["complete"]
             and trial["proof"].get("kinds") == ["document", "spreadsheet"], "trial_required")
    _require(adapter._activation_limit(root) == 3, "activation_required")
    active = adapter._active_records(root)
    _require(len(active) == 3 and all(item["complete"] and not item["pending"] for item in active),
             "active_required")
    _require(not _failed_results(root), "source_failure")
    # Bind every old record, including recovery bookkeeping and review data.
    # _gates/_trial_stage/_active_records independently inspect original native
    # outcomes and artifact bytes before these digests can become release input.
    return {path.name: _sha(path) for path in sorted(root.iterdir())
            if path.is_file() and path.suffix == ".json"}


def _text(value, maximum=2000):
    return type(value) is str and 1 <= len(value.strip()) <= maximum


def _verified_evidence(root):
    """Read own qualification without calling the stable-aware adapter gates."""
    offline = read_record(root / "offline.json")
    review = read_record(root / "review.json")
    proposal = read_record(root / "proposal.json")
    _require(type(offline) is dict and type(review) is dict and type(proposal) is dict,
             "verified_gates_changed")
    fixtures = offline.get("fixtures")
    _require(offline.get("candidate") == root.name and offline.get("passed") is True
             and type(fixtures) is list and len(fixtures) == 2
             and all(type(item) is dict for item in fixtures)
             and [item.get("kind") for item in fixtures] == ["document", "spreadsheet"]
             and all(_SHA.fullmatch(str(item.get(key))) for item in fixtures
                     for key in ("source_sha256", "copy_sha256"))
             and proposal.get("candidate") == root.name
             and _text(proposal.get("proposer"), 100)
             and review.get("candidate") == root.name
             and review.get("offline_sha256") == digest(offline)
             and review.get("proposal_sha256") == digest(proposal)
             and _text(review.get("reviewer"), 100)
             and review["reviewer"] != proposal["proposer"], "verified_gates_changed")
    # These readers reauthenticate production plans, native receipts and bytes;
    # neither invokes _gates/_activation_limit or dispatches an Office action.
    trial = _adapter()._trial_stage(root)
    _require(trial is not None and trial["complete"] and not trial["pending"]
             and trial["proof"].get("kinds") == ["document", "spreadsheet"], "trial_required")
    return _adapter()._active_records(root)


def _verified_request(root, request, files, policy):
    expected = {"schema", "qualification", "candidate", "source_candidate", "source_records",
                "implementation_files", "policy_sha256", "proposer", "authorization"}
    _require(type(request) is dict and set(request) == expected and request["schema"] == 2
             and request["qualification"] == "verified"
             and request["candidate"] == request["source_candidate"] == root.name
             and _text(request["proposer"], 100) and _text(request["authorization"]), "request_changed")
    _require(request["implementation_files"] == files and request["policy_sha256"] == policy,
             "implementation_changed")
    snapshots = request["source_records"]
    _require(type(snapshots) is dict and {"candidate.json", "proposal.json", "offline.json",
             "review.json", "trial-intent.json", "trial-proof.json"} <= set(snapshots),
             "source_evidence_changed")
    for name, value in snapshots.items():
        _require(type(name) is str and Path(name).name == name and name.endswith(".json")
                 and not name.startswith("stable-") and type(value) is str and _SHA.fullmatch(value)
                 and _sha(root / name) == value, "source_evidence_changed")
    _verified_evidence(root)
    return request


def _information_source_qualification(root):
    """Authenticate only the reviewed §161 stable source, never a new trial."""
    root = safe_root(root)
    _require(root.name == _INFORMATION_SOURCE, 'source_not_legacy')
    _layout(root)
    _require(not (root / 'stable-failure.json').exists(), 'source_failure')
    manifest = read_record(root / 'candidate.json')
    _require(type(manifest) is dict and digest(manifest) == root.name, 'source_changed')
    request = read_record(root / 'stable-request.json')
    files = request.get('implementation_files') if type(request) is dict else None
    _require(type(files) is dict and digest(files) == manifest.get('implementation_sha256')
             and files.get('windows_task.py') == _INFORMATION_TASK_PAIR[0], 'source_files_changed')
    _verified_request(root, request, files, _INFORMATION_SOURCE_POLICY)
    review = _review(root, request, policy_sha256=_INFORMATION_SOURCE_POLICY)
    release = read_record(root / 'stable-release.json')
    _require(release == {'schema': 1, 'candidate': root.name,
        'candidate_manifest_sha256': digest(manifest), 'request_sha256': digest(request),
        'review_sha256': digest(review), 'implementation_files': files,
        'policy_sha256': _INFORMATION_SOURCE_POLICY, 'source_candidate': root.name,
        'source_records_sha256': digest(request['source_records'])}, 'source_release_changed')
    records = _verified_evidence(root)
    _require(len(records) == 10 and all(item['complete'] and not item['pending'] for item in records),
             'source_active_changed')
    _require(not _failed_results(root), 'source_failure')
    return {path.name: _sha(path) for path in sorted(root.iterdir())
            if path.is_file() and path.suffix == '.json'}


def prepare_verified(store, candidate, *, proposer, authorization):
    """Request final review of this implementation's own completed native trial.

    No activation count is imposed. Existing successful active runs are frozen
    alongside the trial; a failure or unfinished active run blocks preparation.
    """
    adapter = _adapter()
    base = adapter._store(store)
    with adapter.workflow._owner(base):
        root, _ = _identity(base, candidate)
        _require(_text(proposer, 100) and _text(authorization), "request_invalid")
        _layout(root)
        if (root / "stable-request.json").exists():
            request = _request(root)
            _require(request.get("qualification") == "verified"
                     and request["proposer"] == proposer.strip()
                     and request["authorization"] == authorization.strip(), "record_changed")
            return request
        _require(not is_stable(root), "orphan_record")
        records = _verified_evidence(root)
        _require(all(item["complete"] and not item["pending"] for item in records), "active_pending")
        _require(not _failed_results(root), "source_failure")
        snapshots = {path.name: _sha(path) for path in sorted(root.iterdir())
                     if path.is_file() and path.suffix == ".json"}
        request = {"schema": 2, "qualification": "verified", "candidate": candidate,
                   "source_candidate": candidate, "source_records": snapshots,
                   "implementation_files": implementation_files(), "policy_sha256": _policy_sha256(),
                   "proposer": proposer.strip(), "authorization": authorization.strip()}
        _put(root / "stable-request.json", request)
        return request


def _request(root):
    request = read_record(root / "stable-request.json")
    if type(request) is dict and request.get("schema") == 2:
        return _verified_request(root, request, implementation_files(), _policy_sha256())
    expected = {"schema", "candidate", "source_candidate", "source_manifest", "source_files",
                "source_controls", "source_records", "implementation_files", "policy_sha256",
                "proposer", "authorization"}
    _require(type(request) is dict and set(request) == expected and request["schema"] == 1
             and request["candidate"] == root.name and request["source_candidate"] != root.name
             and _text(request["proposer"], 100) and _text(request["authorization"]), "request_changed")
    source_root, manifest = _source_identity(root.parent, request["source_candidate"])
    _require(request["source_manifest"] == manifest, "source_changed")
    files = _compatibility(manifest, request["source_files"], request["source_controls"])
    _require(request["implementation_files"] == files
             and request["policy_sha256"] == _policy_sha256(), "implementation_changed")
    _require(request["source_records"] == _qualification(source_root), "source_evidence_changed")
    return request


def _put(path, value):
    if path.exists():
        _require(read_record(path) == value, "record_changed")
    else:
        write_new(path, value)


def prepare(store, candidate, *, source_candidate, source_files, source_controls,
            proposer, authorization):
    """Record explicit provenance; caller supplies authenticated historical bytes."""
    adapter = _adapter()
    base = adapter._store(store)
    with adapter.workflow._owner(base):
        root, _ = _identity(base, candidate)
        _require(source_candidate != candidate and _text(proposer, 100) and _text(authorization),
                 "request_invalid")
        source_root, manifest = _source_identity(base, source_candidate)
        files = _compatibility(manifest, source_files, source_controls)
        request = {"schema": 1, "candidate": candidate, "source_candidate": source_candidate,
                   "source_manifest": manifest, "source_files": deepcopy(source_files),
                   "source_controls": deepcopy(source_controls), "source_records": _qualification(source_root),
                   "implementation_files": files, "policy_sha256": _policy_sha256(),
                   "proposer": proposer.strip(), "authorization": authorization.strip()}
        _put(root / "stable-request.json", request)
        return request


def _independent_reviewer(root, request, reviewer):
    if not _text(reviewer, 100) or reviewer.strip() == request["proposer"]:
        return False
    if request.get("qualification") == "verified":
        proposal = read_record(root / "proposal.json")
        return (type(proposal) is dict and _text(proposal.get("proposer"), 100)
                and reviewer.strip() != proposal["proposer"].strip())
    return True


def record_review(store, candidate, *, reviewer, note, checks):
    """Bind the independent control-plane review and its targeted test receipts."""
    adapter = _adapter()
    base = adapter._store(store)
    with adapter.workflow._owner(base):
        root, _ = _identity(base, candidate)
        request = _request(root)
        _require(_independent_reviewer(root, request, reviewer)
                 and _text(note) and type(checks) is list and bool(checks), "review_invalid")
        receipts = []
        for item in checks:
            _require(type(item) is dict and set(item) == {"log_path", "sha256", "exit_code"}
                     and type(item["exit_code"]) is int and item["exit_code"] == 0,
                     "checks_required")
            checked = safe_root(item["log_path"])
            _require(checked.stat().st_size > 0 and item["sha256"] == _sha(checked), "checks_required")
            receipts.append({"log_path": str(checked), "sha256": item["sha256"], "exit_code": 0})
        _require(len({item["log_path"] for item in receipts}) == len(receipts), "review_invalid")
        review = {"schema": 1, "candidate": candidate, "request_sha256": digest(request),
                  "policy_sha256": _policy_sha256(), "reviewer": reviewer.strip(),
                  "note": note.strip(), "checks": receipts}
        _put(root / "stable-review.json", review)
        return review


def _review(root, request, *, policy_sha256=None):
    review = read_record(root / "stable-review.json")
    _require(type(review) is dict and set(review) == {
        "schema", "candidate", "request_sha256", "policy_sha256", "reviewer", "note", "checks"}
        and review["schema"] == 1 and review["candidate"] == root.name
        and review["request_sha256"] == digest(request)
        and review["policy_sha256"] == (policy_sha256 or _policy_sha256())
        and _independent_reviewer(root, request, review["reviewer"])
        and _text(review["note"]) and type(review["checks"]) is list and bool(review["checks"]),
        "review_changed")
    paths = []
    for item in review["checks"]:
        _require(type(item) is dict and set(item) == {"log_path", "sha256", "exit_code"}
                 and type(item["exit_code"]) is int and item["exit_code"] == 0, "checks_changed")
        path = safe_root(item["log_path"])
        _require(str(path) == item["log_path"] and _sha(path) == item["sha256"]
                 and path.stat().st_size > 0, "checks_changed")
        paths.append(str(path))
    _require(len(set(paths)) == len(paths), "checks_changed")
    return review


def _new_state(root, active=None):
    adapter = _adapter()
    records = adapter._active_records(root)
    _require(active is None or active == records, "active_changed")
    own = read_record(root / "stable-request.json").get("qualification") == "verified"
    if own:
        _verified_evidence(root)
    else:
        _require(adapter._trial_stage(root) is None, "new_trial_unexpected")
    failures = _failed_results(root)
    latch = root / "stable-failure.json"
    if latch.exists():
        saved = read_record(latch)
        _require(type(saved) is dict and set(saved) == {"schema", "candidate", "failures"}
                 and saved["schema"] == 1 and saved["candidate"] == root.name
                 and type(saved["failures"]) is list and bool(saved["failures"])
                 and all(item in failures for item in saved["failures"]), "failure_latch_changed")
    # Historical failed results remain disqualifying even after successful resume.
    reason = "failure" if failures or latch.exists() else "pending" if any(
        item["pending"] for item in records) else None
    return {"candidate": root.name, "id": adapter._ID,
            "mode": "stable", "can_execute": reason is None, "blocked_reason": reason,
            "remaining": None, "enabled_total": None, "offline": True, "reviewed": True,
            "trial_started": own, "trial_passed": True,
            "used": len(records), "pending": any(item["pending"] for item in records),
            "failed": bool(failures or latch.exists())}


def promote(store, candidate):
    """Publish an unlimited-count release after all immutable gates pass."""
    adapter = _adapter()
    base = adapter._store(store)
    with adapter.workflow._owner(base):
        root, manifest = _identity(base, candidate)
        request = _request(root)
        review = _review(root, request)
        state = _new_state(root)
        _require(state["can_execute"], "release_blocked")
        release = {"schema": 1, "candidate": candidate, "candidate_manifest_sha256": digest(manifest),
                   "request_sha256": digest(request), "review_sha256": digest(review),
                   "implementation_files": implementation_files(), "policy_sha256": _policy_sha256(),
                   "source_candidate": request["source_candidate"],
                   "source_records_sha256": digest(request["source_records"])}
        _put(root / "stable-release.json", release)
        return state


def is_stable(root):
    """Any promotion record reserves the new candidate for explicit release."""
    root = safe_root(root)
    return any(path.name.startswith("stable-") and path.name.endswith(".json")
               for path in root.iterdir())


def _layout(root):
    allowed = {"stable-request.json", "stable-review.json", "stable-release.json", "stable-failure.json"}
    names = {path.name for path in root.iterdir()
             if path.name.startswith("stable-") and path.name.endswith(".json")}
    _require(names <= allowed, "orphan_record")


def validate(root):
    """Validate the complete released provenance, without dispatch or writes."""
    root = safe_root(root)
    _layout(root)
    _require((root / "stable-release.json").is_file(), "release_not_approved")
    root, manifest = _identity(root.parent, root.name)
    request = _request(root)
    review = _review(root, request)
    release = read_record(root / "stable-release.json")
    expected = {"schema": 1, "candidate": root.name, "candidate_manifest_sha256": digest(manifest),
                "request_sha256": digest(request), "review_sha256": digest(review),
                "implementation_files": implementation_files(), "policy_sha256": _policy_sha256(),
                "source_candidate": request["source_candidate"],
                "source_records_sha256": digest(request["source_records"])}
    _require(release == expected, "release_changed")
    return release


def status(root, active=None):
    """Read-only validation; an unfinished request blocks the legacy fallback."""
    root = safe_root(root)
    if not is_stable(root):
        return None
    _layout(root)
    root, _ = _identity(root.parent, root.name)
    if not (root / "stable-release.json").exists():
        _request(root)
        state = _new_state(root, active)
        state.update(can_execute=False, blocked_reason="release_not_approved", reviewed=False,
                     qualification_source=read_record(root / "stable-request.json")["source_candidate"])
        return state
    release = validate(root)
    state = _new_state(root, active)
    state["qualification_source"] = release["source_candidate"]
    return state


def require_ready(root, active=None):
    """Execution-time gate. Call under the existing adapter store owner lock."""
    state = status(root, active)
    _require(state is not None, "release_required")
    _require(state["can_execute"], state["blocked_reason"])
    return state


require = require_ready


def latch_failure(root):
    """Durably remember failures, including reconciliation after process restart."""
    root = safe_root(root)
    state = status(root)
    _require(state is not None, "release_required")
    failures = _failed_results(root)
    path = root / "stable-failure.json"
    if failures and not path.exists():
        write_new(path, {"schema": 1, "candidate": root.name, "failures": failures})
    return state
