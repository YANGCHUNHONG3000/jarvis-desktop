import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import http from 'node:http';
import { createBoundary, apply as applyBoundary } from './plugin.mjs';
import { DESKTOP_PREFIX as P, DESKTOP_TOOLS, validateAgentDesktop, desktopMcpConfig, apply as applyDesktop } from './agent-desktop.mjs';
import { authorizedToolName } from './tool-surface.mjs';
import { makeProfilePatch } from './profile.mjs';

const runtime = process.env.JARVIS_DSH_RUNTIME_ROOT;
const token = 'offline-local-token-not-a-provider-key';
const envelope = (data = {}) => ({ version: '2.6', command: 'check', ok: true,
  data: { disposition: { delivery: 'delivered_verified', retry: 'unsafe' }, post_state: { states: ['checked'] }, ...data } });
const success = body => { const content = [{ type: 'text', text: JSON.stringify(body) }]; return { isError: false, value: { content }, content }; };

function fixture(t, guard = () => ({ ok: true, verified: true, unknown: false })) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'jarvis-agent-desktop-test-'));
  const cleanup = [];
  t.after(async () => { for (const operation of cleanup.reverse()) await operation(); assert.equal(path.dirname(root), path.resolve(os.tmpdir())); assert.ok(path.basename(root).startsWith('jarvis-agent-desktop-test-')); fs.rmSync(root, { recursive: true }); });
  const workspaceRoot = path.join(root, 'workspace'); fs.mkdirSync(workspaceRoot);
  const binary = path.join(root, 'agent-desktop.exe'); fs.writeFileSync(binary, 'fixed offline binary fixture');
  const config = { workspaceRoot, evidenceRoot: path.join(root, 'evidence'), gatewayUrl: 'http://127.0.0.1:19822',
    allowedBrowserHosts: [], agentDesktop: { schema: 1, task: 'Check the approved unique checkbox',
      binary: { path: binary, size: fs.statSync(binary).size, sha256: createHash('sha256').update(fs.readFileSync(binary)).digest('hex') },
      home: path.join(root, 'home', 'agent-desktop'), windows: [{ id: 'hwnd-1234', title: 'Approved test', app_name: 'fixture.exe', pid: 1234, process_instance: 'generation-1' }], tools: [...DESKTOP_TOOLS] } };
  const calls = [];
  const boundary = createBoundary(config, { token, fetchImpl: async (url, options) => {
    const body = JSON.parse(options.body); calls.push({ endpoint: new URL(url).pathname, body });
    return { ok: true, json: async () => guard(body, new URL(url).pathname) };
  } });
  const exec = (raw = 'desktop_check', args = { ref_id: '@snap_1:e1' }, callId = 'call-1') => ({ name: P + raw, arguments: args, callId,
    token: Symbol(callId), agent: { session: { id: 'official-session-1' } }, signal: new AbortController().signal });
  const records = suffix => fs.readdirSync(config.evidenceRoot).filter(file => file.endsWith(suffix)).map(file => JSON.parse(fs.readFileSync(path.join(config.evidenceRoot, file))));
  return { root, config, boundary, calls, exec, records, cleanup };
}

test('desktop whitelist leaves all original desktop schemas and rejects unreviewed capabilities', t => {
  const f = fixture(t);
  for (const raw of DESKTOP_TOOLS) assert.equal(authorizedToolName(f.config, P + raw), true);
  for (const raw of ['desktop_find', 'desktop_click', 'desktop_type', 'desktop_press', 'desktop_clipboard_get', 'desktop_launch', 'desktop_sandbox_exec']) {
    assert.equal(authorizedToolName(f.config, P + raw), false);
    assert.throws(() => f.boundary.authorize(f.exec(raw)), /desktop_tool_denied/);
  }
  assert.equal(authorizedToolName({ ...f.config, agentDesktop: undefined }, P + 'desktop_check'), false);
});

test('explicit v2 profile binds honest foreground policy and refuses invented background qualification', t => {
  const f = fixture(t);
  f.config.agentDesktop.schema = 2;
  f.config.agentDesktop.capability_profile = { observation: 'owned-menu-v1', execution_mode: 'background_required', background_mutations_verified: false };
  assert.equal(validateAgentDesktop(f.config), f.config.agentDesktop);
  for (const mode of ['background_required', 'foreground_allowed']) {
    f.config.agentDesktop.capability_profile.execution_mode = mode;
    assert.equal(validateAgentDesktop(f.config).capability_profile.execution_mode, mode);
  }
  for (const value of [true, null, 'false']) {
    f.config.agentDesktop.capability_profile.background_mutations_verified = value;
    assert.throws(() => validateAgentDesktop(f.config), /profile_invalid/);
  }
  f.config.agentDesktop.capability_profile.background_mutations_verified = false;
  f.config.agentDesktop.schema = 1;
  assert.throws(() => validateAgentDesktop(f.config), /profile_invalid/);
});

test('desktop profile rejects mixed providers and unsafe or duplicate raw tool declarations', t => {
  const f = fixture(t);
  for (const extra of [{ allowedBrowserHosts: ['example.com'] }, { browser: { enabled: true } }, { windowsTools: [{ name: 'desktop_step' }] },
    { officeTools: [{ name: 'office_edit' }] }, { readOnlyContinuation: true }]) assert.throws(() => validateAgentDesktop({ ...f.config, ...extra }), /scope_mixed/);
  for (const tools of [['desktop_click'], ['desktop_check', 'desktop_check'], []]) assert.throws(() => validateAgentDesktop({ ...f.config,
    agentDesktop: { ...f.config.agentDesktop, tools } }), /config_invalid/);
  assert.throws(() => validateAgentDesktop({ ...f.config, agentDesktop: { ...f.config.agentDesktop,
    windows: [{ ...f.config.agentDesktop.windows[0], process_instance: '' }] } }), /config_invalid/);
});

test('official stdio configuration has fixed arguments, isolated home, no reconnect and no ambient override', t => {
  const f = fixture(t);
  const config = desktopMcpConfig(f.config, { AGENT_DESKTOP_HOME: 'old-home', agent_desktop_home: 'lowercase-old-home',
    AGENT_DESKTOP_AGENT_ID: 'other-owner', API_KEY: 'must-not-be-copied', Path: 'ambient' });
  assert.deepEqual(config.args, ['mcp']); assert.equal(config.command, f.config.agentDesktop.binary.path);
  assert.deepEqual(config.env, { AGENT_DESKTOP_HOME: f.config.agentDesktop.home, AGENT_DESKTOP_AGENT_ID: '' });
  assert.deepEqual(config.reconnect, { enabled: false }); assert.equal(config.failOnStartupError, true);
  assert.equal(config.serverName, 'agent-desktop');
});

test('parent before and after surround exactly one unchanged original tool invocation', async t => {
  const order = []; const f = fixture(t, body => { order.push(body.phase); return { ok: true, verified: true, unknown: false }; });
  const exec = f.exec(); const result = success(envelope());
  assert.equal(await f.boundary.execute(exec, async () => { order.push('native'); return result; }), result);
  f.boundary.final(exec, result);
  assert.deepEqual(order, ['before', 'native', 'after']);
  assert.deepEqual(f.calls[0].body, { phase: 'before', name: exec.name, arguments: exec.arguments, call_id: exec.callId });
  assert.deepEqual(f.calls[1].body.result, result);
  assert.equal(f.records('.intent.json')[0].native_dispatch_planned, true);
  assert.equal(f.records('.result.json')[0].native_dispatched, true);
  assert.equal(f.records('.final.json')[0].unknown, false); assert.equal(f.boundary.isBlocked(), false);
});

test('parent rejection records none before intent and never calls original native tool or after', async t => {
  const f = fixture(t, () => ({ ok: false, error: 'ref_owner_changed' }));
  const result = await f.boundary.execute(f.exec(), async () => assert.fail('must not dispatch'));
  assert.equal(result.isError, true); assert.equal(JSON.parse(result.error.message).effects, 'none');
  assert.equal('value' in result, false);
  assert.equal(f.records('.intent.json').length, 0); assert.equal(f.records('.denied.json')[0].native_dispatched, false);
  assert.equal(f.calls.length, 1); assert.equal(f.boundary.isBlocked(), false);
});

test('parent before transport failure cannot create a native effect or an unknown claim', async t => {
  const f = fixture(t, () => { throw new Error('guard offline'); });
  const result = await f.boundary.execute(f.exec(), async () => assert.fail('must not dispatch'));
  assert.equal(JSON.parse(result.error.message).effects, 'none'); assert.equal(f.records('.intent.json').length, 0);
  assert.equal(f.boundary.isBlocked(), false);
});

test('explicit parent noop keeps intent/result/final, skips original tool and sends same noop to after', async t => {
  const noop = { ok: true, jarvis_noop: true, command: 'check', data: { state: 'already_satisfied', native_dispatched: false } };
  const f = fixture(t, body => body.phase === 'before' ? { ok: true, noop_result: noop } : { ok: true, verified: true, unknown: false });
  const exec = f.exec(); const result = await f.boundary.execute(exec, async () => assert.fail('noop must not dispatch'));
  f.boundary.final(exec, result);
  assert.deepEqual(JSON.parse(result.value.content[0].text), noop); assert.deepEqual(f.calls[1].body.result, result);
  assert.equal(f.records('.intent.json')[0].native_dispatch_planned, false);
  assert.equal(f.records('.result.json')[0].native_dispatched, false); assert.equal(f.records('.result.json')[0].jarvis_noop, true);
  assert.equal(f.records('.final.json')[0].unknown, false);
});

test('parent-proven action not_delivered stays none and allows the next native observation', async t => {
  const f = fixture(t, body => body.phase === 'before' ? { ok: true } : { ok: true, verified: false, unknown: false });
  const original = JSON.stringify({ version: '2.6', ok: false, command: 'check', error: { code: 'STALE_REF', disposition: { delivery: 'not_delivered', retry: 'safe' } } });
  const exec = f.exec(); const result = { isError: true, error: { message: original }, content: [{ type: 'text', text: original }] };
  assert.equal(await f.boundary.execute(exec, async () => result), result);
  f.boundary.final(exec, result);
  assert.equal(f.boundary.isBlocked(), false); assert.equal(f.records('.result.json')[0].unknown, false);
  const read = f.exec('desktop_snapshot', { window_id: 'hwnd-1234' }, 'after-known-none');
  const observation = success({ ok: true, command: 'snapshot', data: { complete: true } });
  assert.equal(await f.boundary.execute(read, async () => observation), observation);
  f.boundary.final(read, observation);
  assert.equal(f.boundary.isBlocked(), false);
});

for (const verification of [{ ok: true, verified: false, unknown: true }, { ok: false }, {}]) {
  test('unverified or malformed action proof blocks the next original tool: ' + JSON.stringify(verification), async t => {
    const f = fixture(t, body => body.phase === 'before' ? { ok: true } : verification);
    try { await f.boundary.execute(f.exec(), async () => success(envelope())); } catch { /* malformed after is intentionally fatal */ }
    assert.equal(f.boundary.isBlocked(), true); assert.throws(() => f.boundary.authorize(f.exec('desktop_snapshot', {}, 'next')), /unknown_blocks/);
    assert.equal(f.calls.filter(row => row.body.phase === 'after').length, 1);
    assert.ok(createBoundary(f.config, { token }).isBlocked());
  });
}

test('read-only original not_delivered exception can be reobserved only with explicit parent proof', async t => {
  const message = JSON.stringify({ version: '2.6', ok: false, command: 'snapshot', error: { code: 'TIMEOUT', disposition: { delivery: 'not_delivered', retry: 'safe' } } });
  const f = fixture(t, body => body.phase === 'before' ? { ok: true } : { ok: true, verified: false, unknown: false });
  const exec = f.exec('desktop_snapshot', { window_id: 'hwnd-1234' });
  await assert.rejects(f.boundary.execute(exec, async () => { throw new Error(message); }), error => error.message === message);
  const after = f.calls.find(row => row.body.phase === 'after').body.result;
  assert.equal(after.exception, true); assert.equal(after.error.message, message);
  f.boundary.final(exec, { isError: true, error: { message }, content: [] });
  assert.equal(f.boundary.isBlocked(), false); f.boundary.authorize(f.exec('desktop_snapshot', {}, 'reobserve'));
});

test('unreadable exception proof locks even a read and never retries the original tool', async t => {
  const f = fixture(t, body => body.phase === 'before' ? { ok: true } : { ok: true, verified: false, unknown: true });
  let nativeCalls = 0;
  await assert.rejects(f.boundary.execute(f.exec('desktop_snapshot'), async () => { nativeCalls++; throw new Error('transport lost'); }));
  assert.equal(nativeCalls, 1); assert.equal(f.boundary.isBlocked(), true);
});

test('post-execute canonical value changes cannot overwrite the earlier parent proof', async t => {
  const f = fixture(t); const exec = f.exec(); const result = success(envelope());
  await f.boundary.execute(exec, async () => result);
  f.boundary.final(exec, success(envelope({ changed: true })));
  assert.equal(f.boundary.isBlocked(), true); assert.equal(f.records('.final.json')[0].unknown, true);
});

test('desktop health uses only model/final phases and never creates a pause implementation', async t => {
  const f = fixture(t);
  await f.boundary.desktopHealth('model'); await f.boundary.desktopHealth('final');
  assert.deepEqual(f.calls.map(row => row.body), [{ phase: 'model' }, { phase: 'final' }]);
  assert.equal(fs.existsSync(path.join(f.config.evidenceRoot, 'agent-desktop-pause.json')), false);
});

test('parent-proven model safe stop records none, blocks model dispatch and still permits final seal', async t => {
  const safeStop = { ok: false, verified: false, unknown: false, safe_stop: true, error: 'native_agent_desktop_no_semantic_progress' };
  const f = fixture(t, body => body.phase === 'model' ? safeStop : { ok: true, verified: true, unknown: false });
  let modelCalls = 0;
  const request = async () => { await f.boundary.desktopHealth('model'); modelCalls++; };
  await assert.rejects(request(), /jarvis_agent_desktop_safe_stop/);
  assert.equal(modelCalls, 0); assert.equal(f.boundary.isBlocked(), false);
  assert.equal(fs.existsSync(path.join(f.config.evidenceRoot, 'blocked.json')), false);
  const proof = f.records('.agent-desktop-model.json')[0];
  assert.deepEqual(proof.result, safeStop); assert.equal(proof.model_dispatched, false); assert.equal(proof.safe_stop, true);
  await f.boundary.desktopHealth('final');
  assert.equal(f.records('.agent-desktop-final.json').length, 1); assert.equal(f.boundary.isBlocked(), false);
  assert.deepEqual(f.calls.map(row => row.body), [{ phase: 'model' }, { phase: 'final' }]);
});

for (const [phase, response] of [
  ['model', { ok: false, unknown: false }],
  ['model', { ok: false, safe_stop: true, unknown: true }],
  ['model', { ok: false, safe_stop: true }],
  ['final', { ok: false, safe_stop: true, unknown: false }],
]) test('only the strict model safe-stop response avoids an unknown lock: ' + phase + JSON.stringify(response), async t => {
  const f = fixture(t, () => response);
  await assert.rejects(f.boundary.desktopHealth(phase), /guard_failed/);
  assert.equal(f.boundary.isBlocked(), true);
  assert.equal(fs.existsSync(path.join(f.config.evidenceRoot, 'blocked.json')), true);
});

test('profile resolves installed official MCP client and waits for bootstrap readiness', { skip: !runtime }, t => {
  const f = fixture(t); f.config.runtimeRoot = runtime;
  const rows = makeProfilePatch(f.config); const inserted = rows.find(row => row.insert).insert;
  assert.deepEqual(inserted.find(row => row.id === 'jarvis-boundary').inject, ['jarvisAgentDesktopReady']);
  const bootstrap = inserted.find(row => row.id === 'jarvis-agent-desktop');
  assert.ok(bootstrap.config.nativeModule.includes('dsh-mcp-client'));
  assert.deepEqual(bootstrap.config.agentDesktop, f.config.agentDesktop);
  assert.equal(inserted.some(row => row.id === 'jarvis-playwright'), false);
});

test('bootstrap checks pinned bytes before loading the original MCP client', async t => {
  const f = fixture(t); let loaded = false;
  fs.appendFileSync(f.config.agentDesktop.binary.path, 'changed');
  await assert.rejects(applyDesktop({ plugin: async () => { loaded = true; } }, { ...f.config, nativeModule: pathToFileURL(path.resolve('integrations/dsh-native/plugin.mjs')).href }), /binary_changed/);
  assert.equal(loaded, false);
});

function bootstrapStub(config, onPlugin = () => {}) {
  return { tools: { definitions: () => config.agentDesktop.tools.map(raw => ({ name: P + raw })) },
    plugin: async (module, native) => { onPlugin(module, native); }, provide: () => {} };
}

test('bootstrap leaves a missing home untouched for native owner-only creation', async t => {
  const f = fixture(t);
  const home = f.config.agentDesktop.home;
  const nativeModule = pathToFileURL(path.resolve('integrations/dsh-native/plugin.mjs')).href;
  let delegates = 0;
  assert.equal(fs.existsSync(home), false);
  await applyDesktop(bootstrapStub(f.config, (_module, native) => {
    delegates++; assert.equal(native.env.AGENT_DESKTOP_HOME, home);
    assert.equal(fs.existsSync(home), false); assert.equal(fs.existsSync(path.dirname(home)), false);
  }), { ...f.config, nativeModule });
  assert.equal(delegates, 1); assert.equal(fs.existsSync(home), false);
  assert.equal(fs.existsSync(path.dirname(home)), false);
});

test('bootstrap leaves an existing real native home and its contents unchanged', async t => {
  const f = fixture(t);
  const home = f.config.agentDesktop.home;
  fs.mkdirSync(home, { recursive: true }); fs.writeFileSync(path.join(home, 'native-owner-marker'), 'preserved');
  const before = fs.statSync(home, { bigint: true }).mtimeNs;
  await applyDesktop(bootstrapStub(f.config), { ...f.config,
    nativeModule: pathToFileURL(path.resolve('integrations/dsh-native/plugin.mjs')).href });
  assert.equal(fs.statSync(home, { bigint: true }).mtimeNs, before);
  assert.equal(fs.readFileSync(path.join(home, 'native-owner-marker'), 'utf8'), 'preserved');
});

for (const kind of ['file', 'junction']) test('bootstrap rejects a non-real home without native startup: ' + kind, async t => {
  const f = fixture(t);
  const home = f.config.agentDesktop.home;
  fs.mkdirSync(path.dirname(home), { recursive: true });
  if (kind === 'file') fs.writeFileSync(home, 'must remain a file');
  else { const target = path.join(f.root, 'other-home'); fs.mkdirSync(target); fs.symlinkSync(target, home, 'junction'); }
  let delegates = 0;
  await assert.rejects(applyDesktop(bootstrapStub(f.config, () => { delegates++; }), { ...f.config,
    nativeModule: pathToFileURL(path.resolve('integrations/dsh-native/plugin.mjs')).href }), /home_invalid/);
  assert.equal(delegates, 0);
});

test('installed original SDK discovers genuine upstream schema without UI calls', { skip: !runtime }, async t => {
  const installation = JSON.parse(fs.readFileSync(path.resolve('validation/artifacts/agent-desktop-isolation-20261113/installation.json')));
  const f = fixture(t);
  const require = createRequire(path.join(path.resolve(runtime), 'package.json'));
  const load = pkg => import(pathToFileURL(require.resolve('@deepseek-ai/' + pkg)).href);
  const [{ Context }, { default: SystemPrompt }, { default: Tools }, Native, { createScope }] = await Promise.all([
    load('cordis'), load('dsh-system-prompt'), load('dsh-tools'), load('dsh-tool-executor-native'), load('dsh-scope')]);
  const ctx = new Context(); f.cleanup.push(async () => { await ctx.fiber.dispose(); });
  await ctx.plugin(SystemPrompt); await ctx.plugin(Tools); await ctx.plugin(Native);
  ctx.provide('workingDirectory', { get: () => f.config.workspaceRoot });
  f.config.agentDesktop.binary = { path: path.join(installation.runtime_path, 'agent-desktop.exe'), sha256: installation.files[0].sha256, size: installation.files[0].size };
  assert.equal(fs.existsSync(f.config.agentDesktop.home), false);
  await applyDesktop(ctx, { ...f.config, nativeModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-mcp-client')).href });
  const original = ctx.tools.definitions().filter(tool => tool.name.startsWith(P));
  assert.equal(original.length, 75);
  const agent = { session: { id: 'desktop-schema-only' } }; let scope;
  await ctx.plugin(Object.assign(inner => { scope = createScope(inner, agent); }, { inject: ['tools'] }));
  agent.ctx = scope.ctx;
  const prior = process.env.JARVIS_DSH_LOCAL_TOKEN; process.env.JARVIS_DSH_LOCAL_TOKEN = token;
  t.after(() => { if (prior === undefined) delete process.env.JARVIS_DSH_LOCAL_TOKEN; else process.env.JARVIS_DSH_LOCAL_TOKEN = prior; });
  await applyBoundary(ctx, { ...f.config, nativeExecutorModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-tool-executor-native')).href });
  await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'offline', model: 'offline' } });
  const assembly = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet, signal });
  const selected = assembly.tools.filter(tool => tool.name.startsWith(P));
  assert.deepEqual(selected.map(tool => tool.name).sort(), DESKTOP_TOOLS.map(raw => P + raw).sort());
  const proof = f.records('.tool-surface.json')[0];
  for (const schema of proof.selected_schemas) if (schema.name.startsWith(P)) assert.deepEqual(schema, proof.original_schemas.find(original => original.name === schema.name));
  assert.equal(f.records('.intent.json').length, 0);
  toolSet.dispose(); await scope.dispose();
});

test('official executor and MCP adapter preserve execution, noop and original error through the parent seam', { skip: !runtime }, async t => {
  const f = fixture(t);
  const rpc = []; let mode = 'verified';
  const server = http.createServer(async (req, res) => {
    const pieces = []; for await (const part of req) pieces.push(part);
    const body = JSON.parse(Buffer.concat(pieces)); rpc.push({ endpoint: req.url, body });
    const response = req.url === '/jarvis/block' ? { ok: true }
      : body.phase === 'before' && mode === 'parent_denied' ? { ok: false, delivery: 'none', unknown: false, error: 'fixture_parent_denied' }
      : body.phase === 'model' && mode === 'safe_stop' ? { ok: false, verified: false, unknown: false, safe_stop: true,
        error: 'native_agent_desktop_no_semantic_progress' }
      : body.phase === 'before' && mode === 'noop' ? { ok: true, noop_result: { jarvis_noop: true, ok: true, native_dispatched: false } }
      : body.phase === 'after' ? { ok: true, verified: !['readonly_error', 'known_none', 'unknown'].includes(mode), unknown: mode === 'unknown' }
      : { ok: true };
    res.writeHead(200, { 'content-type': 'application/json' }); res.end(JSON.stringify(response));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  f.cleanup.push(() => new Promise(resolve => server.close(resolve)));
  f.config.gatewayUrl = 'http://127.0.0.1:' + server.address().port;
  const require = createRequire(path.join(path.resolve(runtime), 'package.json'));
  const load = pkg => import(pathToFileURL(require.resolve('@deepseek-ai/' + pkg)).href);
  const [{ Context }, { default: SystemPrompt }, { default: Tools }, Native, { createScope }, { createMcpToolDefinition }] = await Promise.all([
    load('cordis'), load('dsh-system-prompt'), load('dsh-tools'), load('dsh-tool-executor-native'), load('dsh-scope'), load('dsh-mcp-client')]);
  const ctx = new Context(); f.cleanup.push(() => ctx.fiber.dispose());
  await ctx.plugin(SystemPrompt); await ctx.plugin(Tools); await ctx.plugin(Native);
  const agent = { session: { id: 'original-executor-desktop' } }; let scope;
  await ctx.plugin(Object.assign(inner => { scope = createScope(inner, agent); }, { inject: ['tools'] })); agent.ctx = scope.ctx;
  f.cleanup.push(() => scope.dispose());
  ctx.provide('workingDirectory', { get: () => f.config.workspaceRoot });
  const originalSchemas = JSON.parse(fs.readFileSync(path.resolve('validation/artifacts/agent-desktop-isolation-20261113/mcp-schema.json'))).tools_list.result.tools;
  let nativeCalls = 0;
  const originalError = { version: '2.6', ok: false, command: 'get', error: { code: 'STALE_REF', disposition: { delivery: 'not_delivered', retry: 'safe' } } };
  for (const raw of ['desktop_check', 'desktop_get', 'desktop_click', 'desktop_snapshot']) {
    const source = originalSchemas.find(tool => tool.name === raw);
    agent.ctx.tools.register(createMcpToolDefinition(agent.ctx, { name: P + raw, rawName: raw, description: source.description, inputSchema: source.inputSchema,
      call: async (args, execution) => {
        nativeCalls++; assert.equal(execution.agent, agent);
        if (raw === 'desktop_snapshot') {
          assert.deepEqual(args, { window_id: 'hwnd-1234' });
          return { content: [{ type: 'text', text: JSON.stringify({ version: '2.6', ok: true, command: 'snapshot',
            data: { app: 'fixture.exe', window: { id: 'hwnd-1234', title: 'Approved test' }, snapshot_id: 's_fixture', complete: true,
              tree: { ref: '@s_fixture:e1', role: 'window', name: 'Approved test', children: [] } } }) }] };
        }
        assert.equal(args.ref_id, '@snap_1:e1');
        return raw === 'desktop_get' || mode === 'known_none' ? { isError: true, content: [{ type: 'text', text: JSON.stringify(raw === 'desktop_get' ? originalError : { ...originalError, command: 'check' }) }] }
          : { content: [{ type: 'text', text: JSON.stringify(envelope()) }] };
      } }));
  }
  const prior = process.env.JARVIS_DSH_LOCAL_TOKEN; process.env.JARVIS_DSH_LOCAL_TOKEN = token;
  f.cleanup.push(() => { if (prior === undefined) delete process.env.JARVIS_DSH_LOCAL_TOKEN; else process.env.JARVIS_DSH_LOCAL_TOKEN = prior; });
  await applyBoundary(ctx, { ...f.config, nativeExecutorModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-tool-executor-native')).href });
  await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  const call = async (id, raw = 'desktop_check', args = { ref_id: '@snap_1:e1' }) => (await ctx.tools.execute({ agent, signal, maxParallelToolCalls: 1,
    calls: [{ type: 'tool-call', id, name: P + raw, arguments: JSON.stringify(args) }] })).results[0].result;
  assert.equal((await call('first')).isError, false); assert.equal(nativeCalls, 1);
  assert.equal((await call('blocked-click', 'desktop_click')).isError, true); assert.equal(nativeCalls, 1);
  mode = 'parent_denied';
  const denied = await call('parent-refused-snapshot', 'desktop_snapshot', { window_id: 'hwnd-1234' });
  assert.equal(denied.isError, true); assert.equal(nativeCalls, 1);
  assert.equal(JSON.parse(denied.error.message).error, 'fixture_parent_denied');
  assert.equal('value' in denied, false);
  assert.equal(f.records('.intent.json').some(row => row.call_id === 'parent-refused-snapshot'), false);
  assert.equal(rpc.some(row => row.body.phase === 'after' && row.body.call_id === 'parent-refused-snapshot'), false);
  mode = 'verified';
  const snapshot = await call('native-snapshot', 'desktop_snapshot', { window_id: 'hwnd-1234' });
  assert.equal(snapshot.isError, false); assert.equal(nativeCalls, 2);
  assert.equal(JSON.parse(snapshot.value.content[0].text).data.snapshot_id, 's_fixture');
  assert.equal(ctx.get('jarvisBoundary').isBlocked(), false);
  mode = 'noop';
  const noop = await call('noop');
  assert.equal(noop.isError, false); assert.equal(nativeCalls, 2);
  assert.equal(JSON.parse(noop.value.content[0].text).jarvis_noop, true);
  mode = 'readonly_error'; assert.equal((await call('read-error', 'desktop_get')).isError, true); assert.equal(nativeCalls, 3);
  const errorAfter = rpc.find(row => row.body.phase === 'after' && row.body.call_id === 'read-error');
  assert.equal(errorAfter.body.result.isError, true);
  assert.equal(errorAfter.body.result.error.message, JSON.stringify(originalError), JSON.stringify(errorAfter.body.result));
  mode = 'known_none'; assert.equal((await call('known-none')).isError, true); assert.equal(nativeCalls, 4);
  mode = 'verified'; assert.equal((await call('after-known-none')).isError, false); assert.equal(nativeCalls, 5);
  mode = 'safe_stop'; let modelDispatches = 0;
  await assert.rejects(agent.ctx.waterfall('agent/request', { signal }, () => { modelDispatches++; return {}; }), /jarvis_agent_desktop_safe_stop/);
  assert.equal(modelDispatches, 0); assert.equal(nativeCalls, 5); assert.equal(ctx.get('jarvisBoundary').isBlocked(), false);
  mode = 'unknown'; await call('unsafe'); assert.equal(nativeCalls, 6);
  mode = 'verified'; assert.equal((await call('after-unknown', 'desktop_get')).isError, true); assert.equal(nativeCalls, 6);
  assert.equal(ctx.get('jarvisBoundary').isBlocked(), true);
  const finals = f.records('.final.json');
  assert.equal(finals.length, 7); assert.equal(finals.filter(value => value.unknown).length, 1);
});


test('calculator v3 exposes click only inside the explicit isolated calculator scope', t => {
  const f = fixture(t);
  const d = f.config.agentDesktop;
  d.schema = 3;
  d.capability_profile = { observation: 'calculator-controls-v1', execution_mode: 'foreground_allowed', background_mutations_verified: false };
  d.windows[0].app_name = 'CalculatorApp.exe';
  d.tools.push('desktop_click');
  assert.equal(validateAgentDesktop(f.config).schema, 3);
  assert.equal(authorizedToolName(f.config, P + 'desktop_click'), true);
  d.windows[0].app_name = 'explorer';
  assert.throws(() => validateAgentDesktop(f.config), /config_invalid/);
  d.schema = 2;
  d.capability_profile.observation = 'owned-menu-v1';
  assert.equal(authorizedToolName(f.config, P + 'desktop_click'), false);
  assert.throws(() => validateAgentDesktop(f.config), /config_invalid/);
});


test('calculator records native return before parent readback without promoting it to verified', async t => {
  const f = fixture(t);
  Object.assign(f.config.agentDesktop, { schema: 3, capability_profile: {
    observation: 'calculator-controls-v1', execution_mode: 'foreground_allowed', background_mutations_verified: false } });
  f.config.agentDesktop.windows[0].app_name = 'CalculatorApp.exe';
  f.config.agentDesktop.tools.push('desktop_click');
  const exec = f.exec('desktop_click', { ref_id: '@snap_1:e1' }, 'calc-native-return');
  await f.boundary.execute(exec, async () => success({ ok: true, data: { action: 'click', disposition: { delivery: 'delivered_unverified' } } }));
  const rows = f.records('.native-return.json');
  assert.equal(rows.length, 1);
  assert.equal(rows[0].call_id, 'calc-native-return');
  assert.match(rows[0].result_sha256, /^[a-f0-9]{64}$/);
  assert.equal('verified' in rows[0], false);
});
