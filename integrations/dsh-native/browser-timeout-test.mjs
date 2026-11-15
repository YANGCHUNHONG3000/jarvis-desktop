/** Public MCP CLI budget wiring; no model or browser is started here. */
import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import os from 'node:os';
import { spawnSync } from 'node:child_process';
import { makeProfilePatch } from './profile.mjs';
import { apply as bootBrowser, controlledLaunchOptions, INTERACTION_TIMEOUTS } from './browser.mjs';

const runtimeRoot = process.env.JARVIS_DSH_RUNTIME_ROOT;
function browserConfig(version) {
  const loaded = spawnSync('python', ['-c', `import json;from agent_service.dsh_native_web import interaction_config;print(json.dumps(interaction_config('Search Python for getting started',['www.python.org'],version=${version})))`], { encoding: 'utf8' });
  assert.equal(loaded.status, 0, loaded.stderr);
  const rows = makeProfilePatch({ workspaceRoot: process.cwd(), evidenceRoot: path.join(os.tmpdir(), 'jarvis-timeout-no-write'),
    gatewayUrl: 'http://127.0.0.1:19822', runtimeRoot, allowedBrowserHosts: ['www.python.org'],
    browserInteraction: JSON.parse(loaded.stdout), browser: { enabled: true, headless: true, executablePath: path.join(process.cwd(), 'approved-msedge.exe') } });
  return rows.find(row => row.insert).insert.find(row => row.id === 'jarvis-playwright').config;
}

test('v3 uses the original CLI and public runtime helper with fixed bounded action/navigation/call budgets', { skip: !runtimeRoot }, () => {
  const config = browserConfig(3);
  const options = controlledLaunchOptions(config);
  assert.deepEqual(config.nativeTimeouts, INTERACTION_TIMEOUTS);
  assert.ok(config.nativeRuntimeModule.endsWith('/lib/types/mcp.js'));
  assert.ok(options.args[0].endsWith(path.join('@playwright', 'mcp', 'cli.js')));
  assert.deepEqual(options.args.slice(-4), ['--timeout-action', '30000', '--timeout-navigation', '60000']);
  assert.equal(options.toolCallTimeoutMs, 90000);
  assert.ok(options.args.includes('--isolated') && options.args.includes('--headless'));
  assert.ok(!options.args.some(value => ['--cdp-endpoint','--user-data-dir','--caps','--extension'].includes(value)));
  assert.deepEqual(browserConfig(4).nativeTimeouts, config.nativeTimeouts);
});

test('v1 and v2 retain the original provider launch options exactly', { skip: !runtimeRoot }, () => {
  for (const version of [1, 2]) {
    const config = browserConfig(version);
    assert.deepEqual(Object.keys(config).sort(), ['nativeConfig','nativeModule']);
    assert.deepEqual(Object.keys(config.nativeConfig).sort(), ['executablePath','headless','mode']);
    assert.equal(config.nativeConfig.toolCallTimeoutMs, undefined);
  }
});

test('v3 rejects unbounded or attachment budgets and clears ambient Playwright settings', { skip: !runtimeRoot }, () => {
  const config = browserConfig(3);
  for (const changed of [
    { ...config, nativeTimeouts: { ...INTERACTION_TIMEOUTS, action: 0 } },
    { ...config, nativeTimeouts: { ...INTERACTION_TIMEOUTS, action: 600000 } },
    { ...config, nativeConfig: { ...config.nativeConfig, mode: 'attach' } },
    { ...config, nativeConfig: { ...config.nativeConfig, headless: false } },
    { ...config, nativeConfig: { ...config.nativeConfig, toolCallTimeoutMs: 0 } },
  ]) assert.throws(() => controlledLaunchOptions(changed), /timeout_scope_invalid/);
  const name = 'PLAYWRIGHT_MCP_CDP_ENDPOINT', old = process.env[name];
  process.env[name] = 'http://user-existing-browser.invalid';
  try { assert.equal(controlledLaunchOptions(config).env[name], ''); }
  finally { if (old === undefined) delete process.env[name]; else process.env[name] = old; }
});

test('v3 bootstrap mounts the actual upstream public helper without starting a browser or using a model', { skip: !runtimeRoot }, async () => {
  const listeners = [], cleanups = [];
  const ctx = { browserUse: { providerName: null, register(value) { this.providerName = value; return () => {}; } },
    effect(generator) { for (const cleanup of generator()) cleanups.push(cleanup); },
    on(name, callback) { listeners.push({ name, callback }); },
    get: () => ({ preflightBrowser: async () => {} }),
    plugin: () => assert.fail('v3 must use the public helper with explicit CLI options'),
    provide(name, value) { assert.equal(name, 'jarvisBrowserReady'); assert.equal(value.provider, 'playwright-mcp'); },
  };
  await bootBrowser(ctx, browserConfig(3));
  assert.equal(ctx.browserUse.providerName, 'playwright-mcp');
  assert.ok(listeners.some(listener => listener.name === 'agent/created'));
  for (const cleanup of cleanups.reverse()) await cleanup();
});
