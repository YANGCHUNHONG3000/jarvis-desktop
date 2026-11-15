/** Offline integration against the installed official runtime; no model/browser. */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { spawnSync } from 'node:child_process';
import { apply, createBoundary } from './plugin.mjs';
import { INTERNAL_TOOL } from './browser-interaction.mjs';

const runtime = process.env.JARVIS_DSH_RUNTIME_ROOT;

async function runtimeFixture(t) {
  const require = createRequire(path.join(path.resolve(runtime), 'package.json'));
  const load = pkg => import(pathToFileURL(require.resolve('@deepseek-ai/' + pkg)).href);
  const [{ Context }, { default: SystemPrompt }, { default: Tools, defineTool }, Native, { createScope }] = await Promise.all([
    load('cordis'), load('dsh-system-prompt'), load('dsh-tools'), load('dsh-tool-executor-native'), load('dsh-scope'),
  ]);
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'jarvis-dsh-runtime-test-'));
  t.after(() => { assert.equal(path.dirname(root), path.resolve(os.tmpdir())); assert.ok(path.basename(root).startsWith('jarvis-dsh-runtime-test-')); fs.rmSync(root, { recursive: true }); });
  const workspaceRoot = path.join(root, 'workspace'); fs.mkdirSync(workspaceRoot);
  const ctx = new Context();
  t.after(async () => { await ctx.fiber.dispose(); });
  await ctx.plugin(SystemPrompt); await ctx.plugin(Tools); await ctx.plugin(Native);
  const agent = { session: { id: 'test-native' } };
  let scope;
  await ctx.plugin(Object.assign(inner => { scope = createScope(inner, agent); }, { inject: ['tools'] }));
  agent.ctx = scope.ctx;
  ctx.provide('workingDirectory', { get: () => workspaceRoot });
  const old = process.env.JARVIS_DSH_LOCAL_TOKEN; process.env.JARVIS_DSH_LOCAL_TOKEN = 'offline-local-token-no-platform-key';
  t.after(() => { if (old === undefined) delete process.env.JARVIS_DSH_LOCAL_TOKEN; else process.env.JARVIS_DSH_LOCAL_TOKEN = old; });
  const oldWeb = process.env.JARVIS_DSH_WEB_TOKEN; process.env.JARVIS_DSH_WEB_TOKEN = 'offline-web-token-only-no-platform-key';
  t.after(() => { if (oldWeb === undefined) delete process.env.JARVIS_DSH_WEB_TOKEN; else process.env.JARVIS_DSH_WEB_TOKEN = oldWeb; });
  const evidenceRoot = path.join(root, 'evidence');
  const config = { workspaceRoot, evidenceRoot, gatewayUrl: 'http://127.0.0.1:19822', allowedBrowserHosts: ['example.com'],
    nativeExecutorModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-tool-executor-native')).href };
  return { ctx, root, workspaceRoot, evidenceRoot, agent, scope, defineTool, config };
}

test('official executor keeps guarded web click/type native and denies direct probes and stale snapshot refs', { skip: !runtime }, async t => {
  const { ctx, root, evidenceRoot, agent, scope, defineTool, config } = await runtimeFixture(t);
  const loaded = spawnSync('python', ['-c', "import json;from agent_service.dsh_native_web import interaction_config;print(json.dumps(interaction_config('Search Python for getting started',['www.python.org'])))"], { encoding: 'utf8' });
  assert.equal(loaded.status, 0, loaded.stderr);
  config.browserInteraction = JSON.parse(loaded.stdout); config.allowedBrowserHosts = ['www.python.org'];
  config.readOnlyContinuation = false;
  let effects = 0;
  const text = value => ({ content: [{ type: 'text', text: typeof value === 'string' ? value : '### Result\n' + JSON.stringify(value) + '\n### Ran Playwright code\nfixed' }] });
  for (const name of ['browser_navigate', 'browser_snapshot', 'browser_type', 'browser_click']) agent.ctx.tools.register(defineTool({
    name: 'mcp__playwright-mcp__' + name, description: name,
    parameters: { url: { type: 'string' }, target: { type: 'string' }, text: { type: 'string' } },
    output: { schema: { type: 'json' }, render: (_args, value) => value.content },
    execute: () => { if (['browser_type','browser_click'].includes(name)) effects++; return text(name === 'browser_snapshot' ? '- textbox "Search" [ref=e3]\n- button "Search" [ref=e4]' : 'native complete'); },
  }));
  agent.ctx.tools.register(defineTool({ name: INTERNAL_TOOL, description: 'must remain hidden', parameters: { code: { type: 'string' } },
    output: { schema: { type: 'json' }, render: (_args, value) => value.content }, execute: ({ code }) => {
      const payload = JSON.parse(code.slice(code.lastIndexOf(')(page, ') + 8, -1));
      const value = { ok: true, operation: payload.operation };
      if (payload.operation === 'snapshot') value.controls = [{ ref: 'e3', identity: 17, kind: 'input' }, { ref: 'e4', identity: 18, kind: 'submit' }];
      if (payload.operation === 'prepare') Object.assign(value, { action: payload.action, args: payload.args, kind: payload.action === 'browser_type' ? 'input' : 'submit', identity: payload.action === 'browser_type' ? 17 : 18,
        url: 'https://www.python.org/', target_url: null, before_requests: 1 });
      if (payload.operation === 'verify') Object.assign(value, { action: payload.action, kind: payload.action === 'browser_type' ? 'input' : 'submit', query: 'getting started', requests: payload.action === 'browser_type' ? 1 : 2,
        url: payload.action === 'browser_type' ? 'https://www.python.org/' : 'https://www.python.org/search/?q=getting+started&submit=',
        content_url: payload.action === 'browser_type' ? 'https://www.python.org/' : 'https://www.python.org/search/?q=getting+started&submit=',
        document_request_id: payload.action === 'browser_type' ? 'request-0002' : 'request-0001' });
      if (payload.operation === 'final') Object.assign(value, { url: 'https://www.python.org/search/?q=getting+started&submit=', content_url: 'https://www.python.org/search/?q=getting+started&submit=', document_request_id: 'request-0001', requests: 2, finished: true });
      return text(value);
    } }));
  await apply(ctx, config);
  await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'test', model: 'test' } });
  const assembly = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet, signal });
  assert.ok(assembly.tools.some(tool => tool.name.endsWith('browser_type')));
  assert.ok(!assembly.tools.some(tool => tool.name === INTERNAL_TOOL));
  await ctx.get('jarvisBoundary').preflightBrowser(agent, signal);
  const call = async (id, name, args) => (await ctx.tools.execute({ agent, signal, toolSet, maxParallelToolCalls: 1,
    calls: [{ type: 'tool-call', id, name: 'mcp__playwright-mcp__' + name, arguments: JSON.stringify(args) }] })).results[0].result;
  assert.equal((await call('direct-probe', 'browser_run_code_unsafe', { code: 'async page => page.close()' })).isError, true);
  assert.equal((await call('no-snapshot', 'browser_type', { target: 'e3', text: 'getting started' })).isError, true);
  assert.equal(effects, 0);
  assert.equal((await call('snapshot-1', 'browser_snapshot', {})).isError, false);
  assert.equal((await call('fill-1', 'browser_type', { target: 'e3', text: 'getting started' })).isError, false);
  assert.equal(effects, 1);
  assert.equal((await call('stale-click', 'browser_click', { target: 'e4' })).isError, true);
  assert.equal(effects, 1);
  assert.equal((await call('snapshot-2', 'browser_snapshot', {})).isError, false);
  assert.equal((await call('click-1', 'browser_click', { target: 'e4' })).isError, false);
  assert.equal(effects, 2);
  const intents = fs.readdirSync(evidenceRoot).filter(file => file.endsWith('.intent.json')).map(file => JSON.parse(fs.readFileSync(path.join(evidenceRoot, file))));
  assert.equal(intents.filter(intent => intent.name === INTERNAL_TOOL).length, 9);
  assert.equal(intents.filter(intent => intent.name.endsWith('browser_type')).length, 1);
  assert.equal(intents.filter(intent => intent.name.endsWith('browser_click')).length, 1);
  await agent.ctx.serial('agent/turn-stopping', { signal, turn: 1 });
  // Inspect genuine original-executor receipt shapes, with a fixture GET
  // journal; historical inspection must not invoke browser or network code.
  const proofRoot = path.join(root, 'proof-run'); fs.mkdirSync(proofRoot);
  fs.cpSync(evidenceRoot, path.join(proofRoot, 'tools'), { recursive: true });
  fs.writeFileSync(path.join(proofRoot, 'profile-input.json'), JSON.stringify(config));
  fs.mkdirSync(path.join(proofRoot, 'web/request-0001'), { recursive: true });
  fs.writeFileSync(path.join(proofRoot, 'web/policy.json'), JSON.stringify(config.browserInteraction));
  const { createHash } = await import('node:crypto');
  fs.writeFileSync(path.join(proofRoot, 'web/capability.json'), JSON.stringify({ schema: 1, token_sha256: createHash('sha256').update(process.env.JARVIS_DSH_WEB_TOKEN).digest('hex') }));
  fs.writeFileSync(path.join(proofRoot, 'web/pin-www.python.org.json'), JSON.stringify({ host: 'www.python.org', address: '93.184.215.14' }));
  fs.writeFileSync(path.join(proofRoot, 'web/request-0001/intent.json'), JSON.stringify({ schema: 1, method: 'GET', request: {
    url: 'https://www.python.org/search/?q=getting+started&submit=', resource: 'document', navigation: true } }));
  fs.writeFileSync(path.join(proofRoot, 'web/request-0001/result.json'), JSON.stringify({ ok: true, status: 200, bytes: 4, body_sha256: 'a'.repeat(64), content_type: 'text/html', effective_url: 'https://www.python.org/search/?q=getting+started&submit=', request_id: 'request-0001' }));
  fs.mkdirSync(path.join(proofRoot, 'web/request-0002'));
  fs.writeFileSync(path.join(proofRoot, 'web/request-0002/intent.json'), JSON.stringify({ schema: 1, method: 'GET', request: {
    url: 'https://www.python.org/', resource: 'document', navigation: true } }));
  fs.writeFileSync(path.join(proofRoot, 'web/request-0002/result.json'), JSON.stringify({ ok: true, status: 200, bytes: 4, body_sha256: 'b'.repeat(64), content_type: 'text/html', effective_url: 'https://www.python.org/', request_id: 'request-0002' }));
  const inspect = () => spawnSync('python', ['-c', "import json,sys;from agent_service.dsh_native_web import inspect_web;print(json.dumps(inspect_web(sys.argv[1])))", proofRoot], { encoding: 'utf8' });
  const inspected = inspect(); assert.equal(inspected.status, 0, inspected.stderr);
  const proof = JSON.parse(inspected.stdout);
  assert.equal(proof.trusted_call_ids.length, 10); assert.equal(proof.action_call_ids.length, 2);
  // Another successful GET for the same URL cannot replace the exact request
  // named by the original action and final proof.
  const exactFolder = path.join(proofRoot, 'web/request-0001');
  const duplicateFolder = path.join(proofRoot, 'web/request-0003');
  fs.cpSync(exactFolder, duplicateFolder, { recursive: true });
  const duplicateResult = JSON.parse(fs.readFileSync(path.join(duplicateFolder, 'result.json')));
  duplicateResult.request_id = 'request-0003';
  fs.writeFileSync(path.join(duplicateFolder, 'result.json'), JSON.stringify(duplicateResult));
  const heldFolder = path.join(proofRoot, 'held-request-0001');
  assert.equal(path.dirname(exactFolder), path.join(proofRoot, 'web'));
  fs.renameSync(exactFolder, heldFolder);
  const replacedRequest = inspect(); assert.notEqual(replacedRequest.status, 0);
  assert.ok(replacedRequest.stderr.includes('navigation_request_binding_changed'));
  fs.renameSync(heldFolder, exactFolder);
  fs.unlinkSync(path.join(duplicateFolder, 'intent.json')); fs.unlinkSync(path.join(duplicateFolder, 'result.json')); fs.rmdirSync(duplicateFolder);
  const pinFile = path.join(proofRoot, 'web/pin-www.python.org.json');
  const preservedPin = fs.readFileSync(pinFile); fs.unlinkSync(pinFile);
  const missingPin = inspect(); assert.notEqual(missingPin.status, 0); assert.ok(missingPin.stderr.includes('pin_proof_missing'));
  fs.writeFileSync(pinFile, preservedPin);
  const probeFile = fs.readdirSync(path.join(proofRoot, 'tools')).find(file => file.endsWith('.intent.json') && JSON.parse(fs.readFileSync(path.join(proofRoot, 'tools', file))).name === INTERNAL_TOOL);
  const changed = JSON.parse(fs.readFileSync(path.join(proofRoot, 'tools', probeFile)));
  changed.arguments.code = changed.arguments.code.replace('payload.local_token', 'payload.other_token');
  fs.writeFileSync(path.join(proofRoot, 'tools', probeFile), JSON.stringify(changed));
  const rejected = inspect(); assert.notEqual(rejected.status, 0); assert.ok(rejected.stderr.includes('probe_source_changed'));
  toolSet.dispose(); await scope.dispose();
});

test('original executor safely stops after three web refusals; observations do not reset and verified actions do', { skip: !runtime }, async t => {
  const { ctx, evidenceRoot, agent, scope, defineTool, config } = await runtimeFixture(t);
  const loaded = spawnSync('python', ['-c', "import json;from agent_service.dsh_native_web import interaction_config;print(json.dumps(interaction_config('Search Python for getting started',['www.python.org'])))"], { encoding: 'utf8' });
  assert.equal(loaded.status, 0, loaded.stderr);
  config.browserInteraction = JSON.parse(loaded.stdout); config.allowedBrowserHosts = ['www.python.org'];
  let effects = 0;
  const text = value => ({ content: [{ type: 'text', text: typeof value === 'string' ? value : '### Result\n' + JSON.stringify(value) }] });
  for (const name of ['browser_navigate', 'browser_snapshot', 'browser_type']) agent.ctx.tools.register(defineTool({
    name: 'mcp__playwright-mcp__' + name, description: name, parameters: { url: { type: 'string' }, target: { type: 'string' }, text: { type: 'string' } },
    output: { schema: { type: 'json' }, render: (_args, value) => value.content },
    execute: () => { if (name === 'browser_type') effects++; return text(name === 'browser_snapshot' ? '- searchbox [ref=f1e31]' : 'complete'); },
  }));
  agent.ctx.tools.register(defineTool({ name: INTERNAL_TOOL, description: 'internal', parameters: { code: { type: 'string' } },
    output: { schema: { type: 'json' }, render: (_args, value) => value.content }, execute: ({ code }) => {
      const payload = JSON.parse(code.slice(code.lastIndexOf(')(page, ') + 8, -1));
      return text({ ok: true, operation: payload.operation, controls: [{ ref: 'f1e31', identity: 1, kind: 'input' }] });
    } }));
  await apply(ctx, config); await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  await ctx.get('jarvisBoundary').preflightBrowser(agent, signal);
  let seq = 0;
  const call = async (name, args = {}) => (await ctx.tools.execute({ agent, signal, maxParallelToolCalls: 1,
    calls: [{ type: 'tool-call', id: 'stop-case-' + (++seq), name: 'mcp__playwright-mcp__' + name, arguments: JSON.stringify(args) }] })).results[0].result;
  const refused = async () => assert.equal((await call('browser_type', { target: 'input[name=q]', text: 'getting started' })).isError, true);
  await refused(); await call('browser_snapshot'); await refused(); await call('browser_snapshot');
  assert.equal(fs.existsSync(path.join(evidenceRoot, 'safe-stop.json')), false);
  assert.equal((await call('browser_type', { target: 'f1e31', text: 'getting started' })).isError, false);
  assert.equal(effects, 1);
  await refused(); await call('browser_snapshot'); await refused(); await call('browser_snapshot');
  assert.equal(fs.existsSync(path.join(evidenceRoot, 'safe-stop.json')), false);
  await refused();
  const stop = JSON.parse(fs.readFileSync(path.join(evidenceRoot, 'safe-stop.json')));
  assert.equal(stop.denied_count, 3); assert.equal(stop.completed_actions, 1);
  assert.equal(stop.last_denial_effect_dispatched, false);
  assert.equal(fs.existsSync(path.join(evidenceRoot, 'blocked.json')), false);
  let modelDispatches = 0;
  await assert.rejects(async () => agent.ctx.waterfall('agent/request', { signal }, () => { modelDispatches++; return {}; }), /jarvis_web_repeated_denials_stop/);
  await assert.rejects(async () => ctx.waterfall('llm/stream', {}, () => { modelDispatches++; return {}; }), /jarvis_web_repeated_denials_stop/);
  assert.equal(modelDispatches, 0); assert.equal(effects, 1);
  assert.equal(createBoundary(config).isStopped(), true);
  await scope.dispose();
});

test('v4 original executor pre-denies snapshot selectors, permits whole-page observation and retains actual-read UNKNOWN', { skip: !runtime }, async t => {
  const { ctx, evidenceRoot, agent, scope, defineTool, config } = await runtimeFixture(t);
  const loaded = spawnSync('python', ['-c', "import json;from agent_service.dsh_native_web import interaction_config;print(json.dumps(interaction_config('Read the approved Python page',['www.python.org'])))"], { encoding: 'utf8' });
  assert.equal(loaded.status, 0, loaded.stderr); config.browserInteraction = JSON.parse(loaded.stdout);
  config.allowedBrowserHosts = ['www.python.org'];
  let snapshotDispatches = 0;
  agent.ctx.tools.register(defineTool({ name: 'mcp__playwright-mcp__browser_snapshot', description: 'snapshot', parameters: {
    target: { type: 'string', description: 'Exact ref or unique selector' }, filename: { type: 'string' },
  }, output: { schema: { type: 'json' }, render: (_args, value) => value.content }, execute: args => {
    snapshotDispatches++;
    if (args.target) throw new Error('Ref not found in current snapshot');
    return { content: [{ type: 'text', text: '- paragraph [ref=e2]: Captured public page' }] };
  } }));
  agent.ctx.tools.register(defineTool({ name: INTERNAL_TOOL, description: 'internal', parameters: { code: { type: 'string' } },
    output: { schema: { type: 'json' }, render: (_args, value) => value.content }, execute: ({ code }) => {
      const payload = JSON.parse(code.slice(code.lastIndexOf(')(page, ') + 8, -1));
      return { content: [{ type: 'text', text: '### Result\n' + JSON.stringify({ ok: true, operation: payload.operation, controls: [] }) }] };
    } }));
  await apply(ctx, config); await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'test', model: 'test' } });
  const assembly = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet, signal });
  const schema = assembly.tools.find(tool => tool.name.endsWith('browser_snapshot'));
  assert.equal(schema.parameters.properties.target.pattern, '^(f\\d+)?e\\d+$');
  assert.ok(schema.parameters.properties.target.description.includes('Omit target'));
  const call = async (id, args) => (await ctx.tools.execute({ agent, signal, toolSet,
    calls: [{ type: 'tool-call', id, name: 'mcp__playwright-mcp__browser_snapshot', arguments: JSON.stringify(args) }] })).results[0].result;
  const denied = await call('main-selector', { target: 'main' });
  assert.equal(denied.isError, true); assert.equal(snapshotDispatches, 0);
  const denials = fs.readdirSync(evidenceRoot).filter(file => file.endsWith('.denied.json')).map(file => JSON.parse(fs.readFileSync(path.join(evidenceRoot, file))));
  assert.ok(denials[0].reason.includes('读取整页请省略target'));
  assert.equal(fs.readdirSync(evidenceRoot).filter(file => file.endsWith('.intent.json')).length, 0);
  assert.equal((await call('whole-page', {})).isError, false); assert.equal(snapshotDispatches, 1);
  assert.equal(ctx.get('jarvisBoundary').isBlocked(), false);
  assert.equal((await call('stale-but-valid-native-ref', { target: 'f1e99' })).isError, true);
  assert.equal(snapshotDispatches, 2); assert.equal(ctx.get('jarvisBoundary').isBlocked(), true);
  assert.ok(fs.existsSync(path.join(evidenceRoot, 'blocked.json')));
  toolSet.dispose(); await scope.dispose();
});

test('official registry assembly hides scoped MCP mutations while original native pipeline retains nonce preflight and receipts', { skip: !runtime }, async t => {
  const { ctx, evidenceRoot, agent, scope, defineTool, config } = await runtimeFixture(t);
  let dispatched = 0;
  const tool = name => defineTool({ name, description: name, parameters: name.endsWith('browser_navigate') ? { url: { type: 'string' } } : {},
    output: { schema: { type: 'json' }, render: () => [{ type: 'text', text: 'complete native receipt' }] },
    execute: () => { dispatched++; return { complete: true }; } });
  ctx.tools.register(tool('read')); ctx.tools.register(tool('bash'));
  for (const name of ['browser_navigate', 'browser_snapshot', 'browser_click', 'browser_type', 'browser_tabs']) {
    agent.ctx.tools.register(tool('mcp__playwright-mcp__' + name));
  }
  await apply(ctx, config);
  // The upstream event is awaited before first step preparation.
  await ctx.serial('agent/created', { agent });
  assert.equal(agent.ctx.tools.get('bash', agent), undefined);
  // Upstream restrict intentionally exempts same-scope MCP registrations.
  assert.ok(agent.ctx.tools.get('mcp__playwright-mcp__browser_click', agent));
  const signal = new AbortController().signal;
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'test', model: 'test' } });
  const assembly = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet, signal });
  assert.deepEqual(assembly.tools.map(v => v.name), ['mcp__playwright-mcp__browser_navigate', 'mcp__playwright-mcp__browser_snapshot', 'read']);
  await ctx.get('jarvisBoundary').preflightBrowser(agent, signal);
  assert.equal(dispatched, 1);
  const denied = await ctx.tools.execute({ agent, signal,
    calls: [{ type: 'tool-call', id: 'untrusted-blank', name: 'mcp__playwright-mcp__browser_navigate', arguments: '{"url":"about:blank"}' }] });
  assert.equal(denied.results[0].result.isError, true); assert.equal(dispatched, 1);
  const mutation = await ctx.tools.execute({ agent, signal, toolSet,
    calls: [{ type: 'tool-call', id: 'hidden-mutation', name: 'mcp__playwright-mcp__browser_click', arguments: '{}' }] });
  assert.equal(mutation.results[0].result.isError, true); assert.equal(dispatched, 1);
  ctx.tools.register(tool('subagent'));
  const laterSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'test', model: 'test' } });
  const later = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet: laterSet, signal });
  assert.deepEqual(later.tools.map(v => v.name), assembly.tools.map(v => v.name));
  const receiptFiles = fs.readdirSync(evidenceRoot);
  assert.equal(receiptFiles.filter(file => file.endsWith('.tool-surface.json')).length, 3);
  assert.equal(receiptFiles.filter(file => file.endsWith('.denied.json')).length, 2);
  for (const suffix of ['.intent.json', '.result.json', '.final.json', '.browser-preflight.json']) {
    assert.equal(receiptFiles.filter(file => file.endsWith(suffix)).length, 1, suffix);
  }
  toolSet.dispose(); laterSet.dispose(); await scope.dispose();
});

test('official runtime read-only continuation exposes four reads and rejects old mutation/browser/Windows calls before dispatch', { skip: !runtime }, async t => {
  const { ctx, workspaceRoot, evidenceRoot, agent, scope, defineTool, config } = await runtimeFixture(t);
  const inputFile = path.join(workspaceRoot, 'original.txt'); fs.writeFileSync(inputFile, 'original evidence');
  const before = fs.readFileSync(inputFile); let dispatched = 0;
  const names = ['read', 'read_image', 'glob', 'grep', 'write', 'edit', 'todo_write', 'ask_user_question',
    'desktop_observe', 'desktop_step', 'mcp__playwright-mcp__browser_navigate', 'mcp__playwright-mcp__browser_snapshot'];
  for (const name of names) agent.ctx.tools.register(defineTool({ name, description: name, parameters: { file_path: { type: 'string' } },
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    execute: () => { dispatched++; return fs.readFileSync(inputFile, 'utf8'); } }));
  await apply(ctx, { ...config, readOnlyContinuation: true });
  await ctx.serial('agent/created', { agent });
  const signal = new AbortController().signal;
  const toolSet = await ctx.tools.resolve({ agent, signal, modelSelection: { provider: 'test', model: 'test' } });
  const assembly = await ctx.systemPrompt.assemble({ scope: agent, agent, toolSet, signal });
  assert.deepEqual(assembly.tools.map(tool => tool.name), ['glob', 'grep', 'read', 'read_image']);
  // Old-session model call names remain possible in history; they must fail at
  // the original native pipeline's pre-execute boundary even while registered.
  const calls = names.filter(name => !['read', 'read_image', 'glob', 'grep'].includes(name)).map((name, index) =>
    ({ type: 'tool-call', id: 'old-' + index, name, arguments: JSON.stringify({ file_path: inputFile }) }));
  const rejected = await ctx.tools.execute({ agent, signal, toolSet, calls });
  assert.equal(rejected.results.length, calls.length); assert.ok(rejected.results.every(row => row.result.isError));
  assert.equal(dispatched, 0);
  const read = await ctx.tools.execute({ agent, signal, toolSet,
    calls: [{ type: 'tool-call', id: 'new-read', name: 'read', arguments: JSON.stringify({ file_path: inputFile }) }] });
  assert.equal(read.results[0].result.isError, false); assert.equal(dispatched, 1);
  assert.deepEqual(fs.readFileSync(inputFile), before);
  const files = fs.readdirSync(evidenceRoot);
  assert.equal(files.filter(file => file.endsWith('.intent.json')).length, 1);
  assert.equal(files.filter(file => file.endsWith('.denied.json')).length, calls.length);
  assert.equal(files.filter(file => file.endsWith('.browser-preflight.json')).length, 0);
  assert.equal(files.includes('blocked.json'), false);
  toolSet.dispose(); await scope.dispose();
});
