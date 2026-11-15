This integration mounts a boundary plugin beside the official DSH profile. It
keeps the upstream loop, session persistence, file tools and Playwright provider.
It does not import the older four-tool bridge.

The optional `agentDesktop` pilot uses the original MCP client and the pinned
Apache-2.0 [Vercel agent-desktop v1.3.1](https://github.com/vercel-labs/agent-desktop/tree/v1.3.1).
It stays disabled until a per-task Explorer/WPS scope is reviewed. The local
binary is expected at `data/agent_desktop_runtime/v1.3.1-windows-x64/agent-desktop.exe`;
its SHA-256 is enforced by the parent and bootstrap. The installer binary and
private captures are not source assets. Only nine original schema tools are
admitted: scoped snapshot/get/is, set_value, select, check/uncheck, expand/collapse.
Click, headed input, clipboard, arbitrary launch and document-body writes remain
outside this pilot. Existing Windows/Office/browser modes remain separate.

Use the native DSH panel's `agent-desktop 隔离试用…` to select windows and bind each
WPS document to its full local path. `边界暂停` lets the current call finish; it
does not kill a tool. One reviewed continuation retains the original SDK session
and working directory, writes only a new output prefix, and observes fresh refs
from a new upstream-created private home. Old completed actions are not replayed.
The default short task-store path is required on the tested Windows runtime.

The November 13 trial verified Explorer selection and WPS File-menu Toggle
states, plus actual session restoration without repeating selection. It did
**not** pass foreground preservation, menu-content reading, report delivery or
artifact handoff. It therefore does not replace the existing providers. The
resume read-result pruning fix has offline original-SDK and ledger tests only;
old failed/unsealed tasks stay unchanged. See `docs/PROJECT_STATE.md` §198 for
actual costs, evidence and the next bounded acceptance task.

Generate an overlay with `node integrations/dsh-native/profile.mjs config.json
patch.json`. Both files are launcher-owned; an existing patch is never replaced.
Config fields are `profile` (`headless` or `web`), `runtimeRoot`, `workspaceRoot`,
`evidenceRoot`, `gatewayUrl`, `tokenEnv`, `allowedBrowserHosts`, optional `browser`
(`enabled`, `headless`, `executablePath`) and optional `windowsTools` supplied by
the parent. `model`, `contextWindow`, `maxTokens`, `rpcTimeoutMs` are optional.
`writableRoots` defaults to the workspace's `outputs` directory; inputs stay
readable but cannot be edited. Explicit writable roots must remain in workspace.
Web overlays read and retain the four original shipped preset declarations,
including their native Loader expressions, while disabling schedule and install
tools. Automatic agent-instruction discovery is disabled at host and preset
levels, so an isolated workspace beneath another repository does not inherit
that repository's AGENTS/CLAUDE files. JSON overlays preserve the upstream
`__jsExpr` representation.

The parent sets a random local token in `JARVIS_DSH_LOCAL_TOKEN`, never a real API
key. The unmodified pi-ai adapter uses the parent's loopback `/v1` endpoint.
The plugin posts Windows calls unchanged to `/jarvis/windows`; unknown tool
outcomes additionally post only `{ "reason": "tool_unknown" }` to `/jarvis/block`.
Local durable locks stop subsequent tools and model calls even if that RPC fails.
Incomplete intents and saved unknown results remain blocked on restart.

Launch from the isolated workspace with a clean environment, separate
`DSH_HOME`, `HOME`/`USERPROFILE`, and `DSH_TELEMETRY_DISABLED=1`. Use the official
CLI with `--profile headless --patch patch.json --json` for a task or `--profile
web --patch patch.json --no-open --host 127.0.0.1 --port 0`. Hooks are mounted
before the provided `jarvisBoundary` service admits the runner or loop. The
gateway must reject model calls after an unknown outcome as a second stop.
Browser packages resolve from `runtimeRoot` to exact file URLs. The thin browser
bootstrap awaits the original provider and publishes `jarvisBrowserReady` only
after registration; the task boundary waits for it. The original provider then
requires its actual per-Session MCP connection before Agent creation completes.
An appended Agent-created hook then uses the original native tool executor to
open `about:blank`, retaining intent, dispatch and final receipts. Only this
single host-generated session/call ID receives a temporary blank-page grant;
ordinary model navigation retains the public-host policy. The successful durable
preflight marker must precede any model call. Missing packages, connection or
actual browser-launch errors stop Agent creation instead of switching tools.

On Windows the launcher creates the isolated profile's standard
`AppData/Local` and `AppData/Roaming` directories and sets `LOCALAPPDATA` and
`APPDATA` accordingly. Merely assigning arbitrary directories did not satisfy
the browser's Windows known-folder lookup. These paths remain beneath the new
run's isolated `USERPROFILE`; the host browser profile and credentials are not
restored.

Workspace authorization includes reads and searches; symbolic links, junctions,
hard links, alternate data streams, Windows device/ambiguous path components,
path escapes and changed outside working
directories are refused. Native read/write/edit/read_image/glob/grep remain the
implementations. Shell, deletion, plugin installation, schedules, browser input,
evaluation, submission and unknown capabilities are denied. Browser navigation
admits only exact configured public HTTPS hosts, with an isolated launch profile;
this is a navigation authorization gate, not a browser network sandbox for
redirects or subresources. Configure only reviewed public sites. No claim is made
that DSH's Windows workspace-write mode confines host reads at the OS level.

Tool arguments and dispatch results are preserved in append-only, fsynced
receipts outside the writable workspace. A final observer adds the upstream
materialized outcome; late errors or observer-write failures synchronously stop
the local process before any notification RPC. This observer is not the sole
dispatch authority: the earlier intent/result remain, and effect-capable intents
without a final marker block restart. Filesystem failures after dispatch are
conservatively unknown for effect-capable calls. Pure filesystem reads (including
ENOENT) remain recorded failures without an effect-unknown lock. Existing results
are never used to replay a call.

Offline checks: `node --test integrations/dsh-native/test.mjs`.
For an installed-runtime integration check, set `JARVIS_DSH_RUNTIME_ROOT` and run
`node --test integrations/dsh-native/runtime-test.mjs`; it uses the actual
official registry, prompt assembly and native execution pipeline with local
synthetic tools, without a model call or browser launch.

New overlays resolve the official `NativeToolExecutor` class from `runtimeRoot`.
An awaited `agent/created` listener restricts inherited tools and selects an
Agent-local description wrapper around that original class. The wrapper filters
the complete step-resolved definitions, including Agent-local MCP tools that
upstream `tools.restrict` intentionally exempts. Execution delegates unchanged to
the original native class. Only authorized filesystem tools, `todo_write`, the
configured Windows tools and approved-host web/browser reads/navigation are
described. Mixed-action `browser_tabs`, browser inputs, headless user questions,
goal/subagent/job/skill and other unavailable tools are omitted. Dispatch guards
still check arguments and deny hidden calls. Original messages and call/result
associations remain intact. Fsynced `tool-surface.json` receipts retain complete
before/after schemas, names and SHA-256 hashes; evidence failures stop publication.
The launcher's `readOnlyContinuation: true` flag narrows both description and
pre-execute authorization to `read`, `read_image`, `glob` and `grep`. It denies
all other calls, including old-session writes, browser/Windows reads or actions,
and local todo/question tools. The parent must omit browser/Windows setup for
this mode; no browser preflight is needed. This flag grants no permission to
resume an old run: the parent separately verifies eligibility and clones history.

The production trial entry point is `run_jarvis_native_dsh.py`. It uses the
official CLI from a separately installed runtime, a fresh run directory, and
the existing Python CloudClient/SQLite ledger. Pass `--workspace`, `--run-root`
and `--task-file`; add reviewed `--browser-host` values and `--edge` for a browser
task, or `--windows-scope` for existing guarded desktop tools. The scope must
bind the exact task and real window identities. Reusing a run root is refused;
keep prior outputs readable in the workspace to continue with a new task.

The verified local runtime is DSH and its experimental Playwright MCP provider
0.2.2-rc.1, under `data/dsh-native-182/runtime`. The reviewed official source is
`fcc0ad462172522aaf5c93a7b2e01f6b9f0b0159`; it remains unmodified. The npm
lockfile and evidence are local, and exact source-to-npm build equivalence is
not asserted. Both profile generation and task execution use the clean child
environment. On Windows it must contain physical `AppData/Local` and
`AppData/Roaming` directories inside the isolated home; setting environment
variables alone does not satisfy the OS known-folder lookup used by Chromium.

Browser readiness includes a real `about:blank` launch through the original
MCP tool before the first model request. Only an internal, ephemeral call ID
and session can use that preflight exception. Its intent/result/final receipt
and readiness marker are saved; startup failure prevents model use. This does
not bypass the normal public-host policy for model-issued navigation.

This is an isolated migration trial, not yet the default Jarvis UI. Real
acceptance is recorded separately from offline and synthetic startup tests.
General browser click/type/evaluation and arbitrary shell execution are not
enabled. Native file tools, session persistence
and the original agent loop remain upstream implementations. The shared model
transport currently buffers completed responses into SSE and accepts PNG images
within its documented limits; it is not native streaming or unrestricted vision.

Native requests now retry at most three times only when the existing CloudClient
proves a network failure before reservation and paid POST. They use one client
and deadline, with immutable attempt receipts. Pending, paid, accounting and
unknown failures never receive this retry. Raw input, exact duplicate-snapshot
references, actual wire input and their hashes remain available for inspection.

If those three preflight attempts fail after a verified file write, the launcher
can automatically create one read-only child. It checks completed tool receipts,
the actual shared ledger and written bytes, copies the original native session
log, then invokes the official `--session-id` path in a new home. The original
failed run stays failed. Native parsing rejects corrupt logs; before every child
model request, the complete non-system history must match the interrupted input
prefix. Only read/read_image/glob/grep are exposed and accepted. No browser or
Windows executor is started. The child has at most three requests, bounded by
the parent's remaining request allowance, and cannot spawn another continuation.
`--resume-from` uses the same single-claim and budget checks as automatic resume;
omit `--task-file` and supply the original workspace when using it explicitly.

Legacy schema1 failures stay ineligible. Cross-process continuation currently
requires completed `write` results with unchanged exact bytes; `edit`, multiple
writes to the same path, unknown effects, corrupt history and missing final
receipts stop instead. Read-only completion does not imply that a goal needing
new external actions is finished. This is bounded recovery within a command,
not a recurring automation or a replacement scheduling layer.

The main **开始任务** defaults to **DSH（审阅后执行）**. It hands the instruction
to the original native task interface for source and capability review; this
handoff does not execute a task. The separate **DSH 直接执行…** entry opens the
same interface. Different saved drafts or sources require an explicit local
adopt/retain choice, with displaced draft text preserved. Main drafts and sources
are revision-bound so late results cannot clear newer intent. Existing Office,
mail, managed-artifact, batch and retry routes remain explicitly selectable as
**原有办公／邮件流程**; unsupported sources stop before API use instead of losing
their provenance. The main checkbox makes reuse of the prior DSH source explicit,
and the review page shows its concrete files before submission.
The existing CloudClient and shared SQLite remain the only model transport.
Each submission owns a new workspace and one permanent execution claim. File
tasks now use a versioned twenty-request/240-second limit, matching the native
launcher's default call allowance; old unversioned records retain eight. No task
is required to use its allowance. Explicit public-browser/Windows scopes
use twelve requests/360 seconds, with the same shared ledger and bounded recovery.
The UI can infer HTTPS site candidates from the current instruction and list real
Explorer/WPS identities. The user chooses at most two windows and submits that
specific task; these choices clear after submission and never persist on restart
or transfer with artifacts. They do not authorize browser forms, downloads, login,
shell, arbitrary coordinates or additional desktop states.

Before launch the scope is bound to the original instruction, final prompt,
unchanged executable and current window identities. Browser execution reuses the
original Playwright provider; desktop execution reuses DirectDesktopSession and
the existing native verification. Inspection checks the complete actual command,
recomputes the expected patch with the original profile generator, pairs the real
about:blank preflight and native desktop receipts, and verifies artifacts before
handoff. History checks do not rediscover or operate old windows, or require the
current Edge binary to match frozen historical metadata. New dispatch still
requires that executable to match before claiming or starting the task. Approved hosts
restrict explicit tool navigation; they are not a network sandbox for redirects
or subresources. Real acceptance must inspect the observed final URL.

The native task panel also provides **选择办公文件和范围…**. It reuses the existing
Office source catalog and range selector (up to four files and twenty locations),
then exposes `office_observe` and `office_edit` directly to the original DSH loop.
Each exact edit diff needs local approval before the already qualified executor
creates copies and verifies them through WPS. Originals, managed provenance,
formatting and formula checks retain their existing contracts. Newly selected
Office sources are not downgraded to plain native file editing. The first Office
integration combines Office and ordinary file tools; browser/Windows scopes are
not combined with it. The task is limited to 1,000 instruction characters,
twenty model calls and 600 seconds; existing non-Office limits remain unchanged.

Office capability and approval are bound to this task only. A dedicated native
RPC and durable request/result/final receipts are paired with the actual
OfficeSession and qualified child proofs. The launcher requires the real task
submission and resource claims. Failed, unknown or missing Office proof retains
the existing global Office quarantine; Office runs cannot use the pure-file
partial-output or read-only-session-continuation paths. Reopening history only
verifies existing evidence. Editing again requires a newly selected scope.

Verified Office copies carry their managed references into the next task and its
range catalog without another file search. Office outputs remain at the qualified
executor's managed locations; ordinary text reports go under `outputs/`. Office
prompt version 2 makes this distinction explicit; old unversioned Office tasks
keep their original prompt binding. The main legacy managed-source controls
still use their compatibility route; initial Office selection is available in
the native DSH panel.

Windows runs register in the existing protected-resource claims before dispatch.
Missing or unknown native completion keeps that window quarantined across tasks;
history reads never release the quarantine. Known successful runs retain original
native evidence. Existing claims and failures remain unchanged.

After successful receipt and byte verification, the whole output batch becomes
the next task's source. The next explicit submission copies those artifacts into
fresh read-only inputs and supplies compact filenames to the original DSH loop.
It does not append the previous conversation. The old session, artifacts, failure
records and exact source hashes remain available. Native `write` outputs are
currently eligible; `edit`, repeated writes, unknown actions, changed bytes and
missing receipts are refused. A completed read-only child must retain its original
parent/claim/history/ledger proof before the parent's written artifact is eligible.

A separate explicit partial-source path can preserve outputs from a failed,
pure-file task without declaring it successful. It requires the owned process
tree to be closed, no timeout/block/continuation, an unchanged submission/claim
and every input, fully settled calls, complete native tool receipts, and the same
session's unique error final. Missing or unknown effects remain ineligible. The
original failed terminal stays unchanged. Only explicit adoption selects these
verified files for a new instruction; `verified_partial` ancestry is stored and
reverified before copying into a fresh workspace. This never resumes or replays
the failed execution.

Drafts, selected task and source persist locally under `data/dsh-tasks`; reopening
only inspects existing records and never submits. A new draft typed while a task
runs is retained. The UI shows the model's final answer and unfinished-work
explanation as plain text. Process completion and byte verification are distinct
from semantic goal completion. Stop closes only the owned launcher process tree;
pending charges and unknown effects are retained, and claimed tasks cannot execute
again. Interrupted-run displayed charges are verified lower bounds, not a claim
that unresolved calls cost zero. The original task route remains selectable;
scheduled automation stays paused.
