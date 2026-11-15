import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import vm from 'node:vm';
import { ACTIONS, INTERNAL_TOOL, createWebInteraction, nativeText, probeCode, probeResult, validateActionArguments, validateInteraction } from './browser-interaction.mjs';
import { authorizedToolName } from './tool-surface.mjs';

const task = 'Search the Python site for getting started and save a summary.';
const loaded = spawnSync('python', ['-c', `import json;from agent_service.dsh_native_web import interaction_config;print(json.dumps(interaction_config(${JSON.stringify(task)},['www.python.org'])))`], { encoding: 'utf8' });
assert.equal(loaded.status, 0, loaded.stderr);
const policy = JSON.parse(loaded.stdout);
const config = { workspaceRoot: process.cwd(), gatewayUrl: 'http://127.0.0.1:18200', allowedBrowserHosts: ['www.python.org'], browserInteraction: policy };
const exec = (name, args = {}, callId = 'test') => ({ name: 'mcp__playwright-mcp__' + name, arguments: args, callId, agent: { session: { id: 'session' } } });
const native = text => ({ isError: false, value: { content: [{ type: 'text', text }] } });

test('interactive schemas require explicit policy and never expose executable probes or web_fetch', () => {
  assert.equal(validateInteraction(config), policy);
  for (const name of ACTIONS) {
    assert.equal(authorizedToolName(config, 'mcp__playwright-mcp__' + name), true);
    assert.equal(authorizedToolName({ ...config, browserInteraction: undefined }, 'mcp__playwright-mcp__' + name), false);
  }
  assert.equal(authorizedToolName(config, INTERNAL_TOOL), false);
  assert.equal(authorizedToolName(config, 'web_fetch'), false);
  assert.equal(authorizedToolName({ ...config, readOnlyContinuation: true }, 'mcp__playwright-mcp__browser_type'), false);
});

for (const change of [{ readOnlyContinuation: true }, { officeTools: [{ name: 'office_edit' }] }, { windowsTools: [{ name: 'desktop_step' }] }, { allowedBrowserHosts: ['example.com'] }, { browserInteraction: { ...policy, mode: 'anything' } }]) {
  test('policy rejects mixed, resumed or mismatched permissions: ' + JSON.stringify(Object.keys(change)), () => assert.throws(() => validateInteraction({ ...config, ...change })));
}

for (const args of [
  { target: 'input[name=q]', text: 'getting started' }, { target: 'f1foo3', text: 'getting started' },
  { target: 'e3', text: 'private workspace value' }, { target: 'e3', text: 'getting started', slowly: true },
  { target: 'e3', text: 'getting started', code: 'bad' }, { target: 'e3', text: 'getting started', submit: 'yes' },
]) test('type refuses selector, frame, exfiltration and variant arguments: ' + JSON.stringify(args), () => assert.throws(() => validateActionArguments('browser_type', args, task)));

for (const args of [{ target: 'e4', button: 'right' }, { target: 'e4', doubleClick: true }, { target: 'e4', modifiers: ['Control'] }, { target: 'e4', url: 'https://www.python.org/' }]) {
  test('click cannot open variants or supply URLs: ' + JSON.stringify(args), () => assert.throws(() => validateActionArguments('browser_click', args, task)));
}

test('fresh native snapshot supplies the only action refs, consumed once per interaction', async () => {
  const calls = [];
  const guard = createWebInteraction(config, async (_exec, operation, code) => {
    calls.push({ operation, code });
    return { ok: true, operation, controls: [{ ref: 'e3', identity: 17, kind: 'input' }] };
  });
  const action = exec('browser_type', { target: 'e3', text: 'getting started' }, 'fill');
  assert.throws(() => guard.authorize(action, 'browser_type'));
  await guard.after(exec('browser_snapshot', {}, 'snap'), 'browser_snapshot', native('- textbox "Search" [ref=e3]'));
  guard.authorize(action, 'browser_type');
  assert.throws(() => guard.authorize(exec('browser_type', { target: 'e99', text: 'getting started' }), 'browser_type'));
  assert.throws(() => guard.authorize({ ...action, agent: { session: { id: 'different' } } }, 'browser_type'));
  const before = await guard.before(action, 'browser_type');
  assert.equal(before.snapshot_call_id, 'snap');
  assert.throws(() => guard.authorize(action, 'browser_type'));
  assert.deepEqual(calls.map(call => call.operation), ['snapshot', 'prepare']);
  assert.ok(calls.every(call => call.code.includes('"parent_call_id":')));
});

test('native main-frame document prefixes remain intact in snapshot and action capabilities', async () => {
  const observed = [];
  const guard = createWebInteraction(config, async (_exec, operation, code) => {
    const payload = JSON.parse(code.slice(code.lastIndexOf(')(page, ') + 8, -1));
    observed.push(payload);
    return { ok: true, operation, controls: [{ ref: 'f1e93', identity: 7, kind: 'target' }] };
  });
  const action = exec('browser_click', { target: 'f1e93' }, 'open');
  await guard.after(exec('browser_snapshot', {}, 'results'), 'browser_snapshot', native('- link "Python For Beginners" [ref=f1e93]'));
  guard.authorize(action, 'browser_click');
  assert.throws(() => guard.authorize(exec('browser_click', { target: 'e93' }), 'browser_click'));
  await guard.prepare(action, 'browser_click');
  assert.deepEqual(observed[0].refs, ['f1e93']);
  assert.equal(observed[1].args.target, 'f1e93');
});

test('probe parser accepts original MCP text projection and rejects missing/error receipts', () => {
  assert.deepEqual(probeResult(native('### Result\n{"ok":true,"operation":"install"}\n### Ran Playwright code\nfixed')), { ok: true, operation: 'install' });
  assert.throws(() => probeResult(native('unstructured success')));
  assert.throws(() => probeResult(native('### Result\n{"ok":false}')));
  assert.throws(() => probeResult({ ...native('### Result\n{"ok":true}'), isError: true }));
});

function fakePage() {
  const routes = [];
  const context = { addInitScript: async () => {}, routeWebSocket: async () => {}, on: () => {}, route: async (_pattern, callback) => routes.push(callback),
    request: { post: async () => ({ ok: () => true, body: async () => Buffer.from(JSON.stringify({ ok: true, status: 200, headers: { 'content-type': 'text/html' }, body: Buffer.from('safe page').toString('base64') })) }) } };
  class FakePage {
    context() { return context; }
    on() {}
    url() { return 'https://www.python.org/'; }
    mainFrame() { return this; }
  }
  return { page: new FakePage(), routes, context };
}

test('fixed native probe installs request interception with only its short-lived web capability', async () => {
  const old = process.env.JARVIS_DSH_LOCAL_TOKEN;
  process.env.JARVIS_DSH_LOCAL_TOKEN = 'local-only-hidden-token';
  try {
    const f = fakePage();
    const code = probeCode(policy, config.gatewayUrl, 'install', { parent_call_id: 'preflight', local_token: 'local-only-hidden-token' });
    assert.ok(!code.includes("constructor.constructor"));
    const result = await vm.runInNewContext('(' + code + ')')(f.page);
    assert.equal(result.ok, true); assert.equal(f.routes.length, 1);
    assert.ok(!JSON.stringify(result).includes('local-only-hidden-token'));
    let aborted = 0, fulfilled;
    const route = { request: () => ({ method: () => 'GET', isNavigationRequest: () => true, frame: () => f.page, url: () => 'https://www.python.org/', resourceType: () => 'document' }),
      abort: async () => { aborted++; }, fulfill: async value => { fulfilled = value; } };
    await f.routes[0](route);
    assert.equal(aborted, 0); assert.equal(fulfilled.body.toString(), 'safe page');
    await f.routes[0]({ ...route, request: () => ({ method: () => 'POST', isNavigationRequest: () => false }) });
    assert.equal(aborted, 1); assert.equal(f.page.__jarvisPublicGuard.locked, true);
  } finally { if (old === undefined) delete process.env.JARVIS_DSH_LOCAL_TOKEN; else process.env.JARVIS_DSH_LOCAL_TOKEN = old; }
});

test('a native link ref cannot authorize an href replaced on the same DOM node', async () => {
  const now = Date.now();
  const control = { kind: 'target', identity: 7, selector: 'a.result', target_url: 'https://www.python.org/about/help/' };
  const page = { __jarvisPublicGuard: { locked: false, finished: false, query: 'getting started', searched: true,
      url: 'https://www.python.org/search/?q=getting+started&submit=', registry: {},
      refs: new Map([['e7', { ...control, target_url: 'https://www.python.org/about/gettingstarted/', observed: now }]]) },
    url: () => 'https://www.python.org/search/?q=getting+started&submit=',
    evaluate: async (_fn, args) => args.profiles ? 'python_org' : { controls: [control], ambiguous_controls: false, controls_overflow: false },
    locator: () => ({ evaluate: async () => 7 }),
  };
  const code = probeCode(policy, config.gatewayUrl, 'prepare', { action: 'browser_click', args: { target: 'e7' }, parent_call_id: 'action' });
  await assert.rejects(vm.runInNewContext('(' + code + ')')(page), /jarvis_web_control_changed/);
});

test('final guard proof seals the owned context against subsequent requests', async () => {
  const f = fakePage();
  const install = probeCode(policy, config.gatewayUrl, 'install', { parent_call_id: 'preflight', local_token: 'short-lived-only-web-token' });
  await vm.runInNewContext('(' + install + ')')(f.page);
  const final = probeCode(policy, config.gatewayUrl, 'final', { parent_call_id: 'final' });
  assert.equal((await vm.runInNewContext('(' + final + ')')(f.page)).finished, true);
  let aborted = 0;
  f.context.request.post = async () => assert.fail('a sealed context must never dispatch another GET');
  await f.routes[0]({ request: () => ({ method: () => 'GET', isNavigationRequest: () => true }), abort: async () => { aborted++; } });
  assert.equal(aborted, 1);
});
