/** Fixed upstream MCP transport and parent authorization; no desktop planner. */
import fs from 'node:fs';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';

export const name = 'jarvis-agent-desktop-bootstrap';
export const inject = ['tools'];
export const DESKTOP_PREFIX = 'mcp__agent-desktop__';
export const DESKTOP_TOOLS = Object.freeze(['desktop_snapshot', 'desktop_get', 'desktop_is',
  'desktop_set_value', 'desktop_check', 'desktop_uncheck', 'desktop_expand', 'desktop_collapse', 'desktop_select']);
const READ_ONLY = new Set(['desktop_snapshot', 'desktop_get', 'desktop_is']);
const SAFE = new Set([...DESKTOP_TOOLS, 'desktop_click']);
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);

export const desktopRawName = name => typeof name === 'string' && name.startsWith(DESKTOP_PREFIX) ? name.slice(DESKTOP_PREFIX.length) : null;
export const desktopReadOnly = name => READ_ONLY.has(desktopRawName(name));
export const desktopToolAllowed = (config, name) => config.agentDesktop !== undefined
  && (desktopRawName(name) !== 'desktop_click' || config.agentDesktop.schema === 3)
  && SAFE.has(desktopRawName(name)) && config.agentDesktop.tools.includes(desktopRawName(name));

export function validateAgentDesktop(config) {
  if (config.agentDesktop === undefined) return null;
  const desktop = config.agentDesktop;
  if (!object(desktop) || ![1, 2, 3].includes(desktop.schema) || !object(desktop.binary)
      || !path.isAbsolute(desktop.binary.path ?? '') || !/^[a-f0-9]{64}$/.test(desktop.binary.sha256 ?? '')
      || !Number.isSafeInteger(desktop.binary.size) || desktop.binary.size <= 0
      || !path.isAbsolute(desktop.home ?? '') || typeof desktop.task !== 'string' || !desktop.task.trim()
      || !Array.isArray(desktop.tools) || !desktop.tools.length || new Set(desktop.tools).size !== desktop.tools.length
      || desktop.tools.some(tool => !SAFE.has(tool))
      || !Array.isArray(desktop.windows) || !desktop.windows.length || desktop.windows.length > 8
      || new Set(desktop.windows.map(window => window?.id)).size !== desktop.windows.length
      || desktop.windows.some(window => !object(window) || typeof window.id !== 'string' || !window.id
        || typeof window.title !== 'string' || typeof window.app_name !== 'string' || !window.app_name
        || !Number.isSafeInteger(window.pid) || window.pid <= 0
        || typeof window.process_instance !== 'string' || !window.process_instance)) throw new Error('jarvis_agent_desktop_config_invalid');
  if ([2, 3].includes(desktop.schema) && (!object(desktop.capability_profile)
      || Object.keys(desktop.capability_profile).sort().join(',') !== 'background_mutations_verified,execution_mode,observation'
      || desktop.capability_profile.observation !== (desktop.schema === 3 ? 'calculator-controls-v1' : 'owned-menu-v1')
      || !['foreground_allowed', 'background_required'].includes(desktop.capability_profile.execution_mode)
      || desktop.capability_profile.background_mutations_verified !== false)) throw new Error('jarvis_agent_desktop_profile_invalid');
  if ((desktop.schema !== 3 && desktop.tools.includes('desktop_click'))
      || (desktop.schema === 3 && (desktop.windows.length !== 1 || !/^(calculatorapp|calculator|calc)(\.exe)?$/i.test(desktop.windows[0].app_name)
        || !desktop.tools.includes('desktop_click')))
      || (desktop.schema !== 3 && desktop.windows.some(w => /^(calculatorapp|calculator|calc)(\.exe)?$/i.test(w.app_name)))) throw new Error('jarvis_agent_desktop_config_invalid_calculator_scope');
  if (desktop.schema === 1 && desktop.capability_profile !== undefined) throw new Error('jarvis_agent_desktop_profile_invalid');
  if (config.browser?.enabled || config.browserInteraction !== undefined || (config.allowedBrowserHosts ?? []).length
      || (config.windowsTools ?? []).length || (config.officeTools ?? []).length
      || config.readOnlyContinuation === true) throw new Error('jarvis_agent_desktop_scope_mixed');
  return desktop;
}

export function desktopMcpConfig(config, ambient = process.env) {
  const desktop = validateAgentDesktop(config);
  if (!desktop) throw new Error('jarvis_agent_desktop_config_required');
  // The official client supplies its credential-scrubbed parent environment.
  // Clear all ambient provider overrides, then set this run's sole state root.
  const env = Object.fromEntries(Object.keys(ambient).filter(key => key.toUpperCase().startsWith('AGENT_DESKTOP_')).map(key => [key.toUpperCase(), '']));
  env.AGENT_DESKTOP_HOME = desktop.home;
  return { serverName: 'agent-desktop', transport: 'stdio', command: desktop.binary.path,
    args: ['mcp'], cwd: path.resolve(config.workspaceRoot), env, toolCallTimeoutMs: 30000,
    failOnStartupError: true, reconnect: { enabled: false } };
}

export async function apply(ctx, config) {
  const desktop = validateAgentDesktop(config);
  const module = new URL(config.nativeModule);
  if (!desktop || module.protocol !== 'file:') throw new Error('jarvis_local_agent_desktop_client_required');
  const info = fs.lstatSync(desktop.binary.path);
  if (!info.isFile() || info.isSymbolicLink() || info.nlink !== 1 || info.size !== desktop.binary.size
      || createHash('sha256').update(fs.readFileSync(desktop.binary.path)).digest('hex') !== desktop.binary.sha256) throw new Error('jarvis_agent_desktop_binary_changed');
  // Native storage creates its own private owner-only directory. Creating it
  // here would inherit ambient Windows ACLs and defeat the native DACL gate.
  try {
    const home = fs.lstatSync(desktop.home);
    if (home.isSymbolicLink() || !home.isDirectory()) throw new Error('jarvis_agent_desktop_home_invalid');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  await ctx.plugin(await import(module.href), desktopMcpConfig(config));
  for (const raw of desktop.tools) if (!ctx.tools.definitions().some(tool => tool.name === DESKTOP_PREFIX + raw)) throw new Error('jarvis_agent_desktop_tool_missing_' + raw);
  ctx.provide('jarvisAgentDesktopReady', { server: 'agent-desktop', binary_sha256: desktop.binary.sha256 });
}

export function createAgentDesktopGuard(config, { rpc, evidence, lock }) {
  const desktop = validateAgentDesktop(config);
  if (!desktop) return null;
  const save = (file, value) => {
    const fd = fs.openSync(file, 'wx');
    try { fs.writeFileSync(fd, JSON.stringify(value)); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  };
  const payload = (phase, exec, extra = {}) => ({ phase, name: exec.name, arguments: exec.arguments, call_id: exec.callId, ...extra });
  return {
    authorize(exec) {
      if (!desktopToolAllowed(config, exec.name)) throw new Error('jarvis_agent_desktop_tool_denied');
    },
    async before(exec) {
      const response = await rpc('/jarvis/agent-desktop', payload('before', exec), exec.signal);
      if (!object(response) || typeof response.ok !== 'boolean') throw new Error('jarvis_agent_desktop_before_invalid');
      if (response.noop_result !== undefined && (!response.ok || !object(response.noop_result) || response.noop_result.jarvis_noop !== true)) throw new Error('jarvis_agent_desktop_noop_invalid');
      return response;
    },
    async after(exec, result) {
      const response = await rpc('/jarvis/agent-desktop', payload('after', exec, { result }), exec.signal);
      if (!object(response) || response.ok !== true || typeof response.verified !== 'boolean'
          || typeof response.unknown !== 'boolean') throw new Error('jarvis_agent_desktop_after_invalid');
      // The parent distinguishes a proven not_delivered refusal from missing
      // post-action proof. A false verified bit alone says nothing about effect.
      return response;
    },
    async health(phase, signal) {
      let result;
      let safeStop = false;
      try {
        result = await rpc('/jarvis/agent-desktop', { phase }, signal);
        if (phase === 'model' && object(result) && result.ok === false
            && result.safe_stop === true && result.unknown === false) {
          save(path.join(evidence, randomUUID() + '.agent-desktop-' + phase + '.json'),
            { schema: 1, phase, result, model_dispatched: false, safe_stop: true, at: Date.now() });
          safeStop = true;
          throw new Error('jarvis_agent_desktop_safe_stop');
        }
        if (!object(result) || result.ok !== true || result.unknown === true) throw new Error('jarvis_agent_desktop_' + phase + '_guard_failed');
        save(path.join(evidence, randomUUID() + '.agent-desktop-' + phase + '.json'), { schema: 1, phase, result, at: Date.now() });
      } catch (error) {
        if (!safeStop) await lock();
        throw error;
      }
      return result;
    },
  };
}

export function desktopNoopResult(envelope) {
  const content = [{ type: 'text', text: JSON.stringify(envelope) }];
  return { isError: false, value: { content }, content };
}

export function desktopDeniedResult(response) {
  const envelope = { ok: false, jarvis_rejected: true, state: 'rejected', effects: 'none', native_dispatched: false,
    error: response.error ?? response.reason ?? 'jarvis_agent_desktop_parent_denied' };
  const message = JSON.stringify(envelope);
  // ToolRuntime failures require error.message and never carry a success value.
  // Its owning normalizer otherwise copies undefined error into the final JSON.
  return { isError: true, error: { message }, content: [{ type: 'text', text: message }] };
}
