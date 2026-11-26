# Public snapshot checks

## November 26, 2026

This update publishes selected changes for the desktop and native voice
assistants, plus standalone browser speech modules. The public repository
retains its own commit history and its original geometric avatar.

- [CSV comparison](OFFICE_SOURCE_FORMATS.md) reads two local files or the
  verified copies from a completed native task. Offline tests cover literal
  formulas, leading zeros, embedded line breaks and changes in table structure.
- [Article narration](ARTICLE_NARRATION.md) prepares a reading plan from text
  supplied by the operator. Rendering uses an approved plan, local voice profile
  and explicit spending limit. The native chat checks exercise sentence
  streaming, interruption and usage accounting with simulated providers.
- The [time-window calculator](../agent_service/daily_window_feasibility.py)
  takes explicit timestamps and evaluates the overlap in UTC. Tests cover a
  last-entry cutoff, an overnight visit and a repeated local hour.
- The [browser modules](../web/README.md) have 12 offline tests using synthetic
  text and waveforms. They cover when to interrupt, resume and display captions.
  Browser-service deployment, microphone performance and ESP32 firmware are
  outside this release.

The local packaging check verified all 285 files against the voice bundle
manifest and ran article preparation from the extracted package. The
deterministic smoke completed two turns and passed all five invariants.

## 2026-11-14 desktop and complete voice source update

This update exports a fixed committed source snapshot, not in-progress working
files. It adds complete current voice implementation, isolated setup, managed
memory, local wake, web/image opt-ins, startup/avatar, diagnostic export, and
guarded DSH/Office/Windows integrations. Private history, credentials,
recordings, conversations, memory databases, captured documents and downloaded
runtimes/model weights are absent. The public default art is original MIT
geometric artwork, compatible with the six-frame and startup contracts.

On this exported tree, 116 focused offline tests passed and 2 existing cases
skipped. Deterministic smoke processed 2/2 turns; all 5 invariants passed, with
zero network, credentials or audio devices. The voice builder produced a
280-file bundle (plus its bundle manifest) using only this public tree. These are source/packaging checks,
not a fresh-machine install, real cloud activation or microphone acceptance.

DSH's legacy native restart failure 0xC0000409 is not claimed fixed. A separate
zero-cloud diagnostic passed two real read-only snapshots; scripted model
replies do not prove autonomous paid-model task acceptance. A lossless
projection reduced bytes on an old request corpus by 23.0867%; this is not a
measured billed-token reduction. Private receipts and local qualifications
are not published as reusable execution permission.

The voice stress acceptance used synthetic file audio and real output timing;
it does not validate every microphone, accent or subjective hearing quality.
Users supply their own credentials and consent. Complete voice/desktop
unification, arbitrary software control, robots and smart glasses remain in
development or planned. The dated desktop notes below are historical context.

## November 8, 2026 source update

Source baseline: `c95715cc00d67a9c9d5fb7f2d01bb2c4719e9e3c`. The selected
snapshot contains 217 production/launcher and 341 test Python files. The public
repository retains its own history; the source identity is a provenance marker,
not an import of the development repository's Git objects or history.

The selected desktop source includes guarded Windows control providers,
natural-language edits of observed Office targets, native readback, verified
artifact handoff and recovery of supported remaining work. Optional Windows
components are pinned and checked; upstream agent loops, runtime binaries and
unrestricted upstream tools are not distributed as enabled capabilities.

Cloud provider paths share persistent usage/cost accounting. Local owner
authorization can select the limited or unlimited amount mode documented in
the Quickstart; unresolved holds and accounting failures remain stop conditions.

Development-machine evidence covers bounded WPS editing, normal restart and
remaining-step continuation, subsequent Office edits, and one automatic Winapp
selection with independent native verification. Separate retained evidence
covers the MCP provider and selected-window annotation. These are distinct
acceptances, not a claim that all combinations were tested in one run.

The final mixed-workflow development acceptance completed Office → Windows →
Office after a normal GUI restart. All 70 first-stage evidence/output files kept
their original bytes and modification times. Native WPS verification confirmed
one Word paragraph and two Excel cells changed, with styles and formulas
preserved and a formula result of 54. The Windows stage selected the approved
Explorer drive item once without opening it. The final two-file batch was
handed to the next-task entry while preserving a new draft; no additional
downstream task was executed. The associated 93 distinct targeted tests passed.
These results were retained from development, not rerun during publication.

The accepted adapter candidate's bounded trial allowance is exhausted. New
Office execution requires the existing reviewed qualification/activation process;
the release neither resets local counters nor grants fresh approval. Recovery
branches not exercised by the live chain retain their offline-only evidence.
Qualification refusal before planning leaves the step ready with no model call
or child execution; a previously dispatched pending operation is still not
automatically retried.

Public preparation checks inspect the selected source, Python syntax,
dependency closure, exact staged bytes, publication exclusions and retained
public history. The final publication receipt records the source and public
commit identities and completed checks. Native workflows and paid models are
not rerun merely to synchronize source. Earlier test counts below remain
historical and are not current test results.

Private captures, mail, documents, receipts, ledgers, credentials and the private
Git history are excluded. Fresh-machine installation, arbitrary Windows tasks,
general Office compatibility and a complete voice-integrated assistant remain
outside this release's acceptance. Unknown effects are not automatically replayed.

## October 24, 2026 update

The selected source contains 129 production/launcher Python files and 192 test
files. The update adds natural-language routing previews, explicit historical
Office batches, source clarification, Office readiness checks, guarded recovery,
and verified artifact handoff. The ten desktop launchers remain the release scope.

The latest development checkpoint passed 68 targeted tests. Real main-GUI
acceptance selected a two-source table comparison from a natural-language task,
created native WPS Excel/Word reports, automatically handed the new Word to a
follow-up task, and verified another Excel/Word pair. All four outputs were read
back; repeated routing reused its existing plan without a second model call.
These are development-machine results, not tests rerun from the public snapshot.

This synchronization does not rerun functional tests, native Office/browser
operations or paid models. Release checks cover the selected source, Python
syntax, dependency scope, exact staged files and publication exclusions. Private
evidence, credentials, mail, captures, ledgers and the private Git history are not
distributed. Fresh-machine setup and broader Office compatibility remain
unverified; arbitrary Windows actions and general semantic multi-input tasks are
outside the demonstrated scope. Earlier check results below remain historical.

## October 23, 2026 update

This update contains 121 production/launcher Python files and 173 test files.
It keeps the public repository's own history and does not import the private
development repository history, credentials, runtime data, audio or captures.

- All 294 selected Python files parsed successfully. Static local imports and
  sibling test imports were checked for completeness; inspected third-party
  imports are covered by the existing dependency list.
- Independent source review found no release blocker in the selected changes.
  This is a scoped review, not a comprehensive security audit.
- Public-directory test collection succeeded: **4,400 tests collected**. This
  is a discovery/import check, not 4,400 passing tests.
- Targeted offline public-directory validation:

  ```powershell
  python -m pytest tests/test_model_budget.py tests/test_budgeted_model.py tests/test_task_diagnostics.py tests/test_capability_router.py tests/test_adapter_development.py -q --tb=short
  ```

  Result: **91 passed, 1 skipped**. Some checks across the larger suite require
  private captured pages or Office evidence that is intentionally not included;
  they skip when that evidence is absent. No private fixtures were copied to
  make these checks pass.

The update covers bounded adapter development, supported complex document
sources and edits, project-scoped attribution, retained capture import and
recovery, and request-sized model reservations with durable usage anomaly
accounting. The adapter lifecycle supports reviewed implementations; it does
not establish arbitrary autonomous code generation as a working capability.

This update did not repeat native browser/Office acceptance, read a private
inbox, or make paid model calls. Fresh-machine setup remains unverified. The
latest retained five-source formula-comparison task has not completed final
semantic review and Word/Excel delivery; this release does not claim otherwise.
The original release checks below are historical, not new test results.

## Initial public snapshot

This is a source-only desktop release prepared on Windows with Python 3.12.
No claim of a clean-machine installation or full Windows automation is made.

Release preparation included:

- Static Python syntax checks for 90 production/launcher files and 122 test files.
- An independent review of the selected code for credentials, personal data,
  local module dependencies and third-party source copies. Pattern scans are not
  a guarantee that every possible security issue has been found.
- Targeted checks from the public snapshot:

  ```powershell
  python -m pytest tests/test_model_budget.py tests/test_document_table_skill.py tests/test_document_numeric_skill.py tests/test_comparison_crosssite_discovery.py -q
  ```

  Result: **93 passed, 1 skipped**. The skipped check requires a private captured
  page fixture that is intentionally not distributed. No cloud-model calls,
  private inbox reads or native Office actions were performed by this test group.

Existing development-machine browser/Office acceptance informed the capability
description. Private screenshots, documents, mail, captures, budgets and credentials
are not included. This snapshot does not copy the previous repository history.

Next release priorities: fresh-machine onboarding, broader compatibility checks,
and exposing the verified cross-site follow-up entry in the main GUI.

The legacy provider protocol demo is excluded pending redistribution permission; the current SSE companion remains included. Public setup does not ship pre-enabled wake settings or any audio cache.

The optional legacy provider now loads its external protocol dependency only when that provider is constructed. Missing dependencies fail before starting its loop or network; deterministic smoke and the SSE companion do not require the sample. This release-specific import-boundary fix does not change private frozen Runtime files.

The final source freeze also includes the concurrently completed voice-to-WorkBuddy and default-device recovery commits (source 847a188). The voice route is opt-in, bound to the current utterance and text-output scope; remote delivery that is unknown cannot be resent. Device changes are handled only after stream shutdown and accounting, and explicit stop remains effective. Neither physical hot-plug accuracy nor unrestricted remote app control is claimed.
