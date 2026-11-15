/** Official profile overlays; no replacement agent loop or native tools. */
import * as fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { createRequire } from 'node:module';
import { validateInteraction } from './browser-interaction.mjs';
import { INTERACTION_TIMEOUTS } from './browser.mjs';
import { validateAgentDesktop } from './agent-desktop.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DISABLE_TOOLS = new Set(['tool-schedule', 'tool-plugin-manager', 'tool-plugin-market',
  'tool-bash', 'tool-pwsh', 'persistent-bash', 'persistent-pwsh', 'tool-workflow', 'agent-instructions']);

function restrictRows(rows) {
  for (const row of rows) {
    if (DISABLE_TOOLS.has(row.id)) row.disabled = true;
    if (Array.isArray(row.config)) restrictRows(row.config);
    if (Array.isArray(row.config?.plugins)) restrictRows(row.config.plugins);
  }
  return rows;
}

export function makeProfilePatch(config, presetRows = []) {
  validateInteraction(config);
  validateAgentDesktop(config);
  if (config.readOnlyContinuation !== undefined && typeof config.readOnlyContinuation !== 'boolean') throw new Error('readonly_continuation_flag_invalid');
  if (!['headless', 'web'].includes(config.profile ?? 'headless')) throw new Error('unsupported_profile');
  const gateway = new URL(config.gatewayUrl);
  if (gateway.protocol !== 'http:' || gateway.hostname !== '127.0.0.1' || !gateway.port || gateway.pathname !== '/' || gateway.username || gateway.password || gateway.search || gateway.hash) throw new Error('loopback_gateway_required');
  const tokenEnv = config.tokenEnv ?? 'JARVIS_DSH_LOCAL_TOKEN';
  const model = config.model ?? 'gpt-6.1-terra';
  const rows = ['llm-deepseek', 'llm-deepseek-account', 'deepseek-account', 'llm-retry', 'session-title-llm',
    'session-telemetry-otel', 'hmr', 'tool-plugin-manager', 'plugin-manager', 'tool-bash', 'tool-pwsh', 'agent-instructions']
    .map(id => ({ id, disabled: true }));
  rows.push({ id: 'agent-default-model', config: { provider: 'jarvis', model } },
    { id: 'llm-pi-ai', config: { providers: { jarvis: { displayName: 'Jarvis shared ledger',
      apiKeyEnv: tokenEnv, api: 'openai-completions', baseURL: gateway.origin + '/v1',
      models: [{ id: model, name: model, contextWindow: config.contextWindow ?? 131072,
        maxTokens: config.maxTokens ?? 4096, input: ['text', 'image'] }],
      retryPolicy: { mode: 'normal', maxRetries: 0 } } } } },
    { id: 'agent-loop', inject: ['jarvisBoundary'], config: { agents: [], maxParallelToolCalls: 1 } },
    { id: 'working-directory', config: { defaultDirectory: path.resolve(config.workspaceRoot) } },
    { id: 'sandbox-policy', config: { mode: 'workspace-write', workspaceRoot: path.resolve(config.workspaceRoot) } },
    { id: 'permission', config: { presets: { 'workspace-write': { sandbox: 'workspace-write', approval: 'ask' } }, defaultPreset: 'workspace-write' } });
  if ((config.profile ?? 'headless') === 'web') {
    rows.push({ id: 'schedule', disabled: true }, { id: 'ui-schedule', disabled: true });
    for (const preset of presetRows) rows.push({ id: preset.id, config: { ...preset.config,
      plugins: restrictRows(structuredClone(preset.config.plugins)) } });
  } else rows.push({ id: 'headless-runner', inject: ['headlessStartup', 'jarvisBoundary'] });
  const inserted = [{ id: 'jarvis-boundary', name: pathToFileURL(path.join(HERE, 'plugin.mjs')).href,
    ...((config.browser?.enabled || config.agentDesktop) ? { inject: [
      ...(config.browser?.enabled ? ['jarvisBrowserReady'] : []), ...(config.agentDesktop ? ['jarvisAgentDesktopReady'] : [])] } : {}),
    config: { workspaceRoot: path.resolve(config.workspaceRoot), evidenceRoot: path.resolve(config.evidenceRoot),
      readOnlyContinuation: config.readOnlyContinuation === true,
      gatewayUrl: gateway.origin, tokenEnv, allowedBrowserHosts: config.allowedBrowserHosts ?? [],
      writableRoots: (config.writableRoots ?? [path.join(config.workspaceRoot, 'outputs')]).map(value => path.resolve(value)),
      ...(config.runtimeRoot ? { nativeExecutorModule: pathToFileURL(createRequire(path.join(path.resolve(config.runtimeRoot), 'package.json')).resolve('@deepseek-ai/dsh-tool-executor-native')).href } : {}),
      windowsTools: config.windowsTools ?? [],
      ...(config.officeTools !== undefined ? { officeTools: config.officeTools } : {}),
      ...(config.browserInteraction !== undefined ? { browserInteraction: config.browserInteraction } : {}),
      ...(config.agentDesktop !== undefined ? { agentDesktop: config.agentDesktop } : {}),
      rpcTimeoutMs: config.rpcTimeoutMs ?? 30000 } }];
  if (config.agentDesktop) {
    if (!config.runtimeRoot) throw new Error('agent_desktop_runtime_root_required');
    const require = createRequire(path.join(path.resolve(config.runtimeRoot), 'package.json'));
    inserted.push({ id: 'jarvis-agent-desktop', name: pathToFileURL(path.join(HERE, 'agent-desktop.mjs')).href,
      config: { agentDesktop: config.agentDesktop, workspaceRoot: path.resolve(config.workspaceRoot),
        nativeModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-mcp-client')).href } });
  }
  if (config.browser?.enabled) {
    if (!config.runtimeRoot) throw new Error('browser_runtime_root_required');
    const require = createRequire(path.join(path.resolve(config.runtimeRoot), 'package.json'));
    inserted.push({ id: 'jarvis-browser-use', name: pathToFileURL(require.resolve('@deepseek-ai/dsh-browser-use')).href },
      { id: 'jarvis-playwright', name: pathToFileURL(path.join(HERE, 'browser.mjs')).href,
        config: { nativeModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-experimental-browser-use-playwright-mcp')).href,
          nativeConfig: { mode: 'launch', headless: config.browser.headless ?? true,
            ...(config.browser.executablePath ? { executablePath: config.browser.executablePath } : {}),
            ...([3, 4].includes(config.browserInteraction?.schema) ? { toolCallTimeoutMs: INTERACTION_TIMEOUTS.call } : {}) },
          ...([3, 4].includes(config.browserInteraction?.schema) ? {
            nativeRuntimeModule: pathToFileURL(require.resolve('@deepseek-ai/dsh-experimental-browser-use-runtime/mcp')).href,
            nativeCli: pathToFileURL(path.join(path.dirname(require.resolve('@playwright/mcp/package.json')), 'cli.js')).href,
            nativeTimeouts: { ...INTERACTION_TIMEOUTS },
          } : {}) } });
  }
  rows.push({ insert: inserted });
  return rows;
}

export async function loadPresetRows(runtimeRoot) {
  const require = createRequire(path.join(path.resolve(runtimeRoot), 'package.json'));
  const yaml = require('js-yaml');
  const { entryListSchema } = await import(pathToFileURL(require.resolve('@deepseek-ai/cordis-plugin-include')).href);
  const directory = path.dirname(require.resolve('@deepseek-ai/dsh-web-app/package.json'));
  return ['standard', 'ptc', 'cordis', 'minimal'].flatMap(id =>
    yaml.load(fs.readFileSync(path.join(directory, 'presets', id + '.patch.yml'), 'utf8'), { schema: entryListSchema })
      .flatMap(patch => patch.insert ?? []));
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const config = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const presets = config.profile === 'web' ? await loadPresetRows(config.runtimeRoot) : [];
  const rows = makeProfilePatch(config, presets);
  const fd = fs.openSync(process.argv[3], 'wx');
  try { fs.writeFileSync(fd, JSON.stringify(rows, null, 2)); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
}
