import test from 'node:test';
import assert from 'node:assert/strict';
import * as fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createBoundary, apply } from './plugin.mjs';
import { makeProfilePatch } from './profile.mjs';
import { apply as bootBrowser } from './browser.mjs';
import { pathToFileURL } from 'node:url';
import { authorizedToolName, installToolSurface } from './tool-surface.mjs';

function fixture(t, extra = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'jarvis-dsh-native-test-'));
  t.after(() => {
    assert.equal(path.dirname(root), path.resolve(os.tmpdir()));
    assert.ok(path.basename(root).startsWith('jarvis-dsh-native-test-'));
    fs.rmSync(root, { recursive: true });
  });
  const workspaceRoot = path.join(root, 'workspace'); fs.mkdirSync(workspaceRoot);
  const config = { workspaceRoot, writableRoots: [workspaceRoot], evidenceRoot: path.join(root, 'evidence'),
    gatewayUrl: 'http://127.0.0.1:19822', allowedBrowserHosts: ['example.com'], ...extra };
  const rpc = [];
  const boundary = createBoundary(config, { token: 'local-test-token-not-a-platform-key',
    fetchImpl: async (url, options) => { rpc.push({ url: String(url), options }); return { ok: true, json: async () => ({ ok: true }) }; } });
  const exec = (name, args = {}, callId = 'call-1') => ({ name, arguments: args, callId, token: Symbol(callId),
    agent: { session: { id: 'session-1' } }, signal: new AbortController().signal });
  return { root, config, boundary, exec, rpc };
}
const success = value => ({ isError: false, value, content: [{ type: 'text', text: JSON.stringify(value) }] });

test('native Office tools are explicitly scoped and retain original executor receipts', async t => {
  const tools = [{ name: 'office_observe', parameters: { type: 'object', properties: {}, additionalProperties: false } },
    { name: 'office_edit', parameters: { type: 'object', properties: { observation_id: { type: 'string' }, changes: { type: 'array' } } } }];
  const f = fixture(t, { officeTools: tools, allowedBrowserHosts: [] });
  assert.equal(authorizedToolName(f.config, 'office_edit'), true);
  assert.equal(authorizedToolName({ ...f.config, readOnlyContinuation: true }, 'office_edit'), false);
  assert.equal(authorizedToolName({ ...f.config, officeTools: [] }, 'office_edit'), false);
  assert.throws(() => createBoundary({ ...f.config, officeTools: [{ name: 'office_shell' }] }, { token: 'local-test-token-not-a-platform-key' }));
  const args = { observation_id: 'exact-packet', changes: [{ target: 'opaque-target', after: 15 }] };
  const exec = f.exec('office_edit', args);
  assert.deepEqual(await f.boundary.pre(exec, async () => ({ kind: 'allow' })), { kind: 'allow' });
  const result = success({ ok: true, state: 'verified', effects: 'verified' });
  await f.boundary.execute(exec, async () => result); f.boundary.final(exec, result);
  assert.equal(f.boundary.isBlocked(), false);
  const rows = makeProfilePatch({ ...f.config, profile: 'headless', rpcTimeoutMs: 300000 });
  assert.deepEqual(rows.find(row => row.insert).insert.find(row => row.id === 'jarvis-boundary').config.officeTools, tools);
  const oldRows = makeProfilePatch({ ...f.config, officeTools: undefined, profile: 'headless' });
  assert.equal('officeTools' in oldRows.find(row => row.insert).insert.find(row => row.id === 'jarvis-boundary').config, false);
});

test('Office unknown blocks the next original native tool and model request', async t => {
  const f = fixture(t, { officeTools: [{ name: 'office_edit' }] });
  const exec = f.exec('office_edit', {});
  const result = success({ state: 'unknown', effects: 'unknown' });
  await f.boundary.execute(exec, async () => result); f.boundary.final(exec, result);
  assert.equal(f.boundary.isBlocked(), true);
  assert.throws(() => f.boundary.authorize(f.exec('read', { file_path: 'notes.txt' }, 'other')));
});

test('upstream read/write/edit calls stay native and gain durable exact receipts', async t => {
  const f = fixture(t);
  for (const [i, name] of ['write', 'read', 'edit'].entries()) {
    const exec = f.exec(name, { file_path: 'notes.txt', content: 'hello' }, 'call-' + i);
    assert.deepEqual(await f.boundary.pre(exec, async () => ({ kind: 'allow' })), { kind: 'allow' });
    let called = 0;
    const result = success({ native: true });
    assert.equal(await f.boundary.execute(exec, async () => { called++; return result; }), result);
    f.boundary.final(exec, result);
    assert.equal(called, 1);
    const files = fs.readdirSync(f.config.evidenceRoot);
    const intent = files.filter(v => v.endsWith('.intent.json')).map(v => JSON.parse(fs.readFileSync(path.join(f.config.evidenceRoot, v))))
      .find(v => v.call_id === exec.callId);
    assert.deepEqual(intent.arguments, exec.arguments);
  }
  assert.equal(f.boundary.isBlocked(), false);
});

for (const escaped of ['../private.txt', '//server/share', 'notes.txt:secret', 'C:relative.txt']) test('filesystem escape is denied: ' + escaped, async t => {
  const f = fixture(t);
  const result = await f.boundary.pre(f.exec('read', { file_path: escaped }), async () => assert.fail('not dispatched'));
  assert.equal(result.kind, 'deny');
  assert.equal(fs.readdirSync(f.config.evidenceRoot).filter(v => v.endsWith('.intent.json')).length, 0);
});

for (const value of ['outputs/NUL', 'outputs/CON.txt', 'outputs/COM1', 'outputs/file.', 'outputs/file ', 'outputs/.. /private.txt']) test('Windows ambiguous device/path rejected: ' + value, t => {
  const f = fixture(t);
  assert.throws(() => f.boundary.authorize(f.exec('write', { file_path: value })));
});

test('absolute outside path and changed session cwd cannot inherit workspace authorization', t => {
  const f = fixture(t);
  assert.throws(() => f.boundary.authorize(f.exec('read', { file_path: path.join(f.root, 'private.txt') })));
  assert.throws(() => f.boundary.authorize(f.exec('read', { file_path: 'private.txt' }), f.root));
});

test('dangling links, junctions and hard links cannot alias host files', t => {
  const f = fixture(t);
  const outside = path.join(f.root, 'outside'); fs.mkdirSync(outside);
  fs.symlinkSync(outside, path.join(f.config.workspaceRoot, 'junction'), 'junction');
  assert.throws(() => f.boundary.authorize(f.exec('write', { file_path: 'junction/new.txt' })));
  const source = path.join(outside, 'private.txt'); fs.writeFileSync(source, 'private');
  fs.linkSync(source, path.join(f.config.workspaceRoot, 'linked.txt'));
  assert.throws(() => f.boundary.authorize(f.exec('read', { file_path: 'linked.txt' })));
  assert.throws(() => f.boundary.authorize(f.exec('glob', { pattern: '**/*' })));
});

test('glob roots and patterns remain bounded even for reads', t => {
  const f = fixture(t);
  f.boundary.authorize(f.exec('glob', { pattern: '**/*.md' }));
  assert.throws(() => f.boundary.authorize(f.exec('glob', { pattern: '../*' })));
  assert.throws(() => f.boundary.authorize(f.exec('grep', { pattern: 'text', path: '..' })));
});

test('default writes are confined to outputs while inputs remain readable', t => {
  const f = fixture(t, { writableRoots: undefined });
  f.boundary.authorize(f.exec('read', { file_path: 'inputs/reference.txt' }));
  f.boundary.authorize(f.exec('write', { file_path: 'outputs/report.txt' }));
  assert.throws(() => f.boundary.authorize(f.exec('write', { file_path: 'inputs/reference.txt' })));
  assert.throws(() => f.boundary.authorize(f.exec('edit', { file_path: 'README.md' })));
});

test('native filesystem ENOENT remains a recorded read failure without an unknown lock', async t => {
  const f = fixture(t);
  const failure = { isError: true, error: { code: 'FS_NOT_FOUND', message: 'ENOENT' }, content: [] };
  assert.equal(await f.boundary.execute(f.exec('read', { file_path: 'missing.txt' }), async () => failure), failure);
  assert.equal(f.boundary.isBlocked(), false);
  assert.equal(f.rpc.length, 0);
});

for (const name of ['pwsh', 'bash', 'delete', 'move', 'plugin_manager', 'create_schedule', 'run_code', 'mcp__playwright-mcp__browser_click', 'mcp__playwright-mcp__browser_evaluate']) test('unauthorized native capability denied: ' + name, async t => {
  const f = fixture(t);
  assert.equal((await f.boundary.pre(f.exec(name), async () => assert.fail('must not execute'))).kind, 'deny');
});

test('browser navigation requires an exact reviewed public HTTPS host', t => {
  const f = fixture(t);
  const nav = url => f.boundary.authorize(f.exec('mcp__playwright-mcp__browser_navigate', { url }));
  nav('https://example.com/read');
  for (const url of ['http://example.com', 'https://example.com.evil.test', 'https://user:pass@example.com', 'https://example.com:8443', 'https://127.0.0.1', 'file:///secret']) assert.throws(() => nav(url));
  f.boundary.authorize(f.exec('mcp__playwright-mcp__browser_snapshot'));
  assert.throws(() => f.boundary.authorize(f.exec('mcp__playwright-mcp__browser_snapshot', { filename: '../dump.md' })));
});

test('about:blank startup authorization is private, exact and revoked after the host operation', async t => {
  const f = fixture(t);
  const exec = f.exec('mcp__playwright-mcp__browser_navigate', { url: 'about:blank' });
  assert.throws(() => f.boundary.authorize(exec));
  await f.boundary.withBlankPreflight(exec.agent, exec.callId, async () => {
    f.boundary.authorize(exec);
    assert.throws(() => f.boundary.authorize({ ...exec, callId: 'model-chosen-id' }));
    assert.throws(() => f.boundary.authorize({ ...exec, arguments: { url: 'file:///private' } }));
  });
  assert.throws(() => f.boundary.authorize(exec));
});

test('unknown tool result persists a stop, blocks all tools and survives reopen', async t => {
  const f = fixture(t);
  await f.boundary.execute(f.exec('write', { file_path: 'notes.txt' }), async () => success({ effects: 'unknown' }));
  assert.ok(f.boundary.isBlocked());
  assert.ok(fs.existsSync(path.join(f.config.evidenceRoot, 'blocked.json')));
  assert.throws(() => f.boundary.authorize(f.exec('read', { file_path: 'notes.txt' }, 'next')));
  assert.equal(f.rpc.length, 1);
  assert.deepEqual(JSON.parse(f.rpc[0].options.body), { reason: 'tool_unknown' });
  assert.ok(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked());
});

test('known Windows effects-none remains explicit and does not create an unknown lock', async t => {
  const f = fixture(t, { windowsTools: [{ name: 'desktop_step' }] });
  await f.boundary.execute(f.exec('desktop_step'), async () => success({ ok: false, state: 'failed', effects: 'none' }));
  assert.equal(f.boundary.isBlocked(), false);
});

test('lost result or persisted unknown result blocks restart without replay', async t => {
  const f = fixture(t);
  fs.writeFileSync(path.join(f.config.evidenceRoot, 'pending.intent.json'), '{}');
  assert.ok(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked());
  fs.writeFileSync(path.join(f.config.evidenceRoot, 'pending.result.json'), JSON.stringify({ unknown: true }));
  assert.ok(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked());
});

test('thrown dispatch is journaled as unknown and duplicate call never executes again', async t => {
  const f = fixture(t);
  const exec = f.exec('edit', { file_path: 'notes.txt' });
  await assert.rejects(f.boundary.execute(exec, async () => { throw new Error('transport lost'); }));
  assert.equal((await f.boundary.pre(exec, async () => assert.fail('no replay'))).kind, 'deny');
  assert.equal(fs.readdirSync(f.config.evidenceRoot).filter(v => v.endsWith('.intent.json')).length, 1);
});

test('successful call IDs are single-use and successful receipts do not become a restart lock', async t => {
  const f = fixture(t);
  const exec = f.exec('write', { file_path: 'notes.txt' });
  const result = success({ saved: true });
  await f.boundary.execute(exec, async () => result);
  assert.equal(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked(), true);
  f.boundary.final(exec, result);
  assert.equal((await f.boundary.pre(exec, async () => assert.fail('no replay'))).kind, 'deny');
  assert.equal(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked(), false);
});

test('late finalization failure synchronously blocks continuation and remains durable', async t => {
  const f = fixture(t);
  const exec = f.exec('write', { file_path: 'notes.txt' });
  await f.boundary.execute(exec, async () => success({ saved: true }));
  f.boundary.final(exec, { isError: true, error: { code: 'POST_DISPATCH_ABORTED', message: 'cancelled after dispatch' }, content: [] });
  assert.equal(f.boundary.isBlocked(), true);
  assert.equal(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked(), true);
});

test('contained observer journaling errors still stop locally and leave a missing-final restart stop', async t => {
  const f = fixture(t);
  const exec = f.exec('write', { file_path: 'notes.txt' });
  await f.boundary.execute(exec, async () => success({ saved: true }));
  assert.doesNotThrow(() => f.boundary.final(exec, { isError: false, value: 1n, content: [] }));
  assert.equal(f.boundary.isBlocked(), true);
  assert.equal(createBoundary(f.config, { token: 'local-test-token-not-a-platform-key' }).isBlocked(), true);
});

test('plugin mounts standard hooks before publishing startup service and forwards Windows arguments intact', async t => {
  const officeSpec = { name: 'office_edit', parameters: { type: 'object', properties: { changes: { type: 'array' } } } };
  const f = fixture(t, { windowsTools: [{ name: 'desktop_observe', parameters: { type: 'object', properties: {} } }], officeTools: [officeSpec] });
  const events = [], tools = [];
  const forwarded = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => { forwarded.push({ url: String(url), body: JSON.parse(options.body) }); return { ok: true, json: async () => ({ ok: true, state: 'verified' }) }; });
  const old = process.env.JARVIS_DSH_LOCAL_TOKEN;
  process.env.JARVIS_DSH_LOCAL_TOKEN = 'local-test-token-not-a-platform-key';
  t.after(() => { if (old === undefined) delete process.env.JARVIS_DSH_LOCAL_TOKEN; else process.env.JARVIS_DSH_LOCAL_TOKEN = old; });
  const executorFile = path.join(f.root, 'executor.mjs');
  fs.writeFileSync(executorFile, 'export class NativeToolExecutor {}');
  await apply({ workingDirectory: { get: () => f.config.workspaceRoot }, tools: { register: tool => tools.push(tool) },
    on: (name, callback) => events.push({ name, callback }),
    provide: name => { assert.deepEqual(events.map(v => v.name), ['tools/pre-execute', 'tools/execute', 'tools/result', 'agent/created', 'llm/stream']); assert.equal(name, 'jarvisBoundary'); } }, { ...f.config, nativeExecutorModule: pathToFileURL(executorFile).href });
  assert.equal(tools.length, 2);
  assert.equal(tools[0].name, 'desktop_observe');
  assert.equal(typeof tools[0].execute, 'function');
  assert.deepEqual(tools[1].parameters, officeSpec.parameters);
  const args = { observation_id: 'packet', changes: [{ target: 'exact', after: 15 }] };
  assert.deepEqual(await tools[1].execute(args, { callId: 'office-call', signal: new AbortController().signal }), { ok: true, state: 'verified' });
  assert.deepEqual(forwarded, [{ url: 'http://127.0.0.1:19822/jarvis/office', body: { name: 'office_edit', arguments: args, call_id: 'office-call' } }]);
});

test('tool surface omits denied and mixed browser actions without changing historical calls', t => {
  const f = fixture(t, { writableRoots: [], windowsTools: [{ name: 'desktop_observe' }] });
  const names = ['read', 'write', 'edit', 'todo_write', 'ask_user_question', 'enter_plan_mode', 'exit_plan_mode',
    'desktop_observe', 'desktop_step', 'bash', 'mcp__playwright-mcp__browser_navigate',
    'mcp__playwright-mcp__browser_snapshot', 'mcp__playwright-mcp__browser_tabs', 'mcp__playwright-mcp__browser_click',
    'mcp__playwright-mcp__browser_type', 'mcp__foreign__browser_snapshot'];
  assert.deepEqual(names.filter(name => authorizedToolName(f.config, name)), ['read', 'todo_write', 'desktop_observe',
    'mcp__playwright-mcp__browser_navigate', 'mcp__playwright-mcp__browser_snapshot']);
  assert.equal(authorizedToolName({ ...f.config, allowedBrowserHosts: [] }, 'web_fetch'), false);
  assert.equal(authorizedToolName({ ...f.config, allowedBrowserHosts: [] }, 'mcp__playwright-mcp__browser_snapshot'), false);
});

test('supported native describe delegation filters scoped and newly registered tools; execution input is untouched', t => {
  const f = fixture(t);
  const records = [], restrictions = [], globals = [{ name: 'read' }, { name: 'bash' }];
  let selected, blocked = false;
  const scoped = [{ name: 'mcp__playwright-mcp__browser_snapshot' }, { name: 'mcp__playwright-mcp__browser_click' }];
  const agent = { session: { id: 'a' }, ctx: { tools: {
    definitions: scope => scope ? [...globals, ...scoped] : globals,
    restrict: value => restrictions.push(value), setExecutor: value => { selected = value; },
  } } };
  let originalInput;
  const native = { describe: definitions => ({ schemas: definitions.map(tool => ({ name: tool.name })) }),
    execute: input => { originalInput = input; return 'original-result'; } };
  installToolSurface(agent, f.config, native, value => records.push(value), () => blocked);
  assert.deepEqual(restrictions, [{ deny: ['bash'] }]);
  const input = { calls: [{ name: 'mcp__playwright-mcp__browser_navigate', id: 'preflight-nonce' }], agent };
  assert.equal(selected.execute(input), 'original-result'); assert.equal(originalInput, input);
  const definitions = [...globals, ...scoped, { name: 'mcp__playwright-mcp__browser_type' }];
  assert.deepEqual(selected.describe(definitions).schemas.map(tool => tool.name), ['read', 'mcp__playwright-mcp__browser_snapshot']);
  assert.equal(definitions.length, 5); assert.equal(records[1].original_schemas.length, 5);
  blocked = true; assert.throws(() => selected.describe(definitions), /unknown_blocks_model/);
  assert.equal(records.length, 2);
});

test('tool-surface evidence write failure prevents installation or model schema publication', t => {
  const f = fixture(t); let installed = false;
  const agent = { session: { id: 'a' }, ctx: { tools: { definitions: () => [],
    restrict: () => {}, setExecutor: () => { installed = true; } } } };
  const native = { describe: () => ({ schemas: [] }) };
  assert.throws(() => installToolSurface(agent, f.config, native, () => { throw new Error('disk_failure'); }, () => false), /disk_failure/);
  assert.equal(installed, false);
});

test('read-only continuation accepts only the four filesystem reads at schema and dispatch gates', async t => {
  const f = fixture(t, { readOnlyContinuation: true, windowsTools: [{ name: 'desktop_observe' }, { name: 'desktop_step' }] });
  const names = ['read', 'read_image', 'glob', 'grep', 'write', 'edit', 'todo_write', 'ask_user_question',
    'desktop_observe', 'desktop_step', 'web_fetch', 'mcp__playwright-mcp__browser_snapshot', 'mcp__playwright-mcp__browser_navigate'];
  assert.deepEqual(names.filter(name => authorizedToolName(f.config, name)), ['read', 'read_image', 'glob', 'grep']);
  for (const [index, name] of names.filter(name => !authorizedToolName(f.config, name)).entries()) {
    let invoked = false;
    const result = await f.boundary.pre(f.exec(name, {}, 'old-call-' + index), () => { invoked = true; });
    assert.equal(result.kind, 'deny'); assert.match(result.reason, /readonly_continuation_tool_denied/); assert.equal(invoked, false);
  }
  for (const name of ['read', 'read_image']) assert.doesNotThrow(() => f.boundary.authorize(f.exec(name, { file_path: 'note.txt' })));
  for (const name of ['glob', 'grep']) assert.doesNotThrow(() => f.boundary.authorize(f.exec(name, { path: '.', pattern: 'note' })));
  const rows = makeProfilePatch({ ...f.config, profile: 'headless' });
  assert.equal(rows.find(row => row.insert).insert.find(row => row.id === 'jarvis-boundary').config.readOnlyContinuation, true);
  assert.throws(() => makeProfilePatch({ ...f.config, readOnlyContinuation: 'true' }), /flag_invalid/);
});

test('official headless profile uses pi-ai loopback route, no original key or bridge', t => {
  const f = fixture(t);
  const rows = makeProfilePatch({ ...f.config, profile: 'headless' });
  const provider = rows.find(v => v.id === 'llm-pi-ai').config.providers.jarvis;
  assert.equal(provider.api, 'openai-completions'); assert.equal(provider.baseURL, f.config.gatewayUrl + '/v1');
  assert.equal(provider.apiKeyEnv, 'JARVIS_DSH_LOCAL_TOKEN'); assert.equal(provider.retryPolicy.maxRetries, 0);
  assert.ok(rows.find(v => v.id === 'headless-runner').inject.includes('jarvisBoundary'));
  assert.ok(rows.find(v => v.id === 'agent-loop').inject.includes('jarvisBoundary'));
  assert.ok(rows.find(v => v.id === 'agent-instructions').disabled);
  assert.equal(rows.find(v => v.insert).insert.filter(v => v.id === 'jarvis-boundary').length, 1);
});

test('all shipped preset declarations retain native plugins while schedules/install tools are disabled', t => {
  const f = fixture(t);
  const presets = ['standard', 'ptc', 'cordis', 'minimal'].map(id => ({ id: 'preset-' + id,
    config: { id, plugins: [{ id: 'tool-fs', name: 'native-fs' },
      { id: 'nested', group: true, config: [{ id: 'tool-schedule' }, { id: 'tool-plugin-manager' }] },
      { id: 'expr', disabled: { __jsExpr: 'process.platform === "win32"' } }, { id: 'agent-instructions' }] } }));
  const rows = makeProfilePatch({ ...f.config, profile: 'web' }, presets);
  for (const id of ['standard', 'ptc', 'cordis', 'minimal']) {
    const actual = rows.find(v => v.id === 'preset-' + id);
    assert.equal(actual.config.plugins[0].name, 'native-fs');
    assert.ok(actual.config.plugins[1].config.every(v => v.disabled === true));
    assert.deepEqual(actual.config.plugins[2].disabled, { __jsExpr: 'process.platform === "win32"' });
    assert.ok(actual.config.plugins[3].disabled);
  }
  assert.ok(rows.find(v => v.id === 'schedule').disabled && rows.find(v => v.id === 'ui-schedule').disabled);
});

test('browser packages resolve from the installation and runner waits for original provider startup', async t => {
  const f = fixture(t);
  const runtimeRoot = path.join(f.root, 'runtime'); fs.mkdirSync(runtimeRoot);
  fs.writeFileSync(path.join(runtimeRoot, 'package.json'), '{}');
  for (const pkg of ['dsh-browser-use', 'dsh-experimental-browser-use-playwright-mcp', 'dsh-tool-executor-native']) {
    const folder = path.join(runtimeRoot, 'node_modules/@deepseek-ai', pkg); fs.mkdirSync(folder, { recursive: true });
    fs.writeFileSync(path.join(folder, 'package.json'), JSON.stringify({ name: '@deepseek-ai/' + pkg, type: 'module', main: 'index.mjs' }));
    fs.writeFileSync(path.join(folder, 'index.mjs'), 'export function apply(ctx) { ctx.browserUse.providerName = "playwright-mcp"; }');
  }
  const rows = makeProfilePatch({ ...f.config, runtimeRoot, browser: { enabled: true } });
  const inserted = rows.find(v => v.insert).insert;
  assert.ok(inserted.find(v => v.id === 'jarvis-browser-use').name.startsWith('file:'));
  assert.ok(inserted.find(v => v.id === 'jarvis-boundary').inject.includes('jarvisBrowserReady'));
  const config = inserted.find(v => v.id === 'jarvis-playwright').config;
  let provided = false;
  const listeners = [];
  const ctx = { browserUse: {}, on: (name, callback) => listeners.push({ name, callback }),
    get: () => ({ preflightBrowser: async () => {} }),
    plugin: async module => { await Promise.resolve(); module.apply(ctx); },
    provide: name => { assert.equal(name, 'jarvisBrowserReady'); assert.equal(ctx.browserUse.providerName, 'playwright-mcp'); provided = true; } };
  await bootBrowser(ctx, config);
  assert.equal(provided, true);
  assert.equal(listeners[0].name, 'agent/created');
  let modelRequests = 0;
  ctx.get = () => ({ preflightBrowser: async () => { throw new Error('actual browser failed'); } });
  await assert.rejects(async () => {
    await listeners[0].callback({ agent: {}, signal: new AbortController().signal });
    modelRequests++;
  });
  assert.equal(modelRequests, 0);
  provided = false;
  await assert.rejects(bootBrowser(ctx, { ...config, nativeModule: pathToFileURL(path.join(f.root, 'missing.mjs')).href }));
  assert.equal(provided, false);
});
