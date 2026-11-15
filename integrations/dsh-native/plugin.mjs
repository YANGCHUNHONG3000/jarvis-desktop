/** Authorization and durable tool receipts around the unmodified DSH tools. */
import * as fs from 'node:fs';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { installToolSurface } from './tool-surface.mjs';
import { ACTIONS, INTERNAL_TOOL, createWebInteraction, probeResult, validateInteraction } from './browser-interaction.mjs';
import { createAgentDesktopGuard, desktopRawName, desktopReadOnly, desktopNoopResult, desktopDeniedResult } from './agent-desktop.mjs';

export const name = 'jarvis-native-boundary';
export const inject = ['tools', 'llm', 'workingDirectory'];
const hash = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const inside = (root, value) => { const p = path.relative(root, value); return p === '' || (!p.startsWith('..' + path.sep) && p !== '..' && !path.isAbsolute(p)); };
const FILES = new Set(['read', 'read_image', 'write', 'edit']);
const READ_ONLY = new Set(['read', 'read_image', 'glob', 'grep']);
const SEARCH = new Set(['glob', 'grep']);
const LOCAL = new Set(['todo_write', 'ask_user_question', 'enter_plan_mode', 'exit_plan_mode']);
const BROWSER_READ = new Set(['browser_snapshot', 'browser_take_screenshot', 'browser_console_messages', 'browser_network_requests', 'browser_wait_for']);

function durable(file, value) {
  const body = JSON.stringify(value);
  const fd = fs.openSync(file, 'wx');
  try { fs.writeFileSync(fd, body); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
}

export function createBoundary(config, { fetchImpl = globalThis.fetch, token = process.env[config.tokenEnv ?? 'JARVIS_DSH_LOCAL_TOKEN'] } = {}) {
  validateInteraction(config);
  if (config.readOnlyContinuation !== undefined && typeof config.readOnlyContinuation !== 'boolean') throw new Error('readonly_continuation_flag_invalid');
  if (!path.isAbsolute(config.workspaceRoot ?? '') || !path.isAbsolute(config.evidenceRoot ?? '')) throw new Error('jarvis_absolute_roots_required');
  const workspace = fs.realpathSync(config.workspaceRoot);
  if (!fs.statSync(workspace).isDirectory()) throw new Error('jarvis_workspace_not_directory');
  const evidence = path.resolve(config.evidenceRoot);
  if (inside(workspace, evidence) || inside(evidence, workspace)) throw new Error('jarvis_evidence_must_be_separate');
  fs.mkdirSync(evidence, { recursive: true });
  const gateway = new URL(config.gatewayUrl);
  if (gateway.protocol !== 'http:' || gateway.hostname !== '127.0.0.1' || !gateway.port || gateway.username || gateway.password || gateway.search || gateway.hash || gateway.pathname !== '/') throw new Error('jarvis_loopback_gateway_required');
  if (typeof token !== 'string' || token.length < 16) throw new Error('jarvis_local_token_required');
  const hosts = new Set((config.allowedBrowserHosts ?? []).map(v => String(v).toLowerCase()));
  const windows = new Set((config.windowsTools ?? []).map(v => v.name));
  if ([...windows].some(v => !['desktop_observe', 'desktop_step'].includes(v))) throw new Error('jarvis_windows_catalog_invalid');
  const office = new Set((config.officeTools ?? []).map(v => v.name));
  if ([...office].some(v => !['office_observe', 'office_edit'].includes(v))) throw new Error('jarvis_office_catalog_invalid');
  let blocked = fs.existsSync(path.join(evidence, 'blocked.json'));
  let stopped = fs.existsSync(path.join(evidence, 'safe-stop.json'));
  let consecutiveWebDenials = 0;
  let completedWebActions = 0;
  for (const file of fs.readdirSync(evidence).filter(v => v.endsWith('.intent.json'))) {
    const intent = JSON.parse(fs.readFileSync(path.join(evidence, file), 'utf8'));
    const result = path.join(evidence, file.replace('.intent.json', '.result.json'));
    if (!fs.existsSync(result) || JSON.parse(fs.readFileSync(result, 'utf8')).unknown === true) blocked = true;
    if (intent.requires_final === true) {
      const final = path.join(evidence, file.replace('.intent.json', '.final.json'));
      if (!fs.existsSync(final) || JSON.parse(fs.readFileSync(final, 'utf8')).unknown === true) blocked = true;
    }
  }
  const awaitingFinal = new Map();
  const trustedBlankCalls = new Set();
  const trustedProbes = new Map();
  let web = null;
  let desktop = null;
  const desktopOutcomes = new Map();
  const key = exec => {
    if (!exec.agent?.session?.id || typeof exec.callId !== 'string' || !exec.callId) throw new Error('jarvis_call_identity_required');
    return hash([String(exec.agent.session.id), exec.callId]);
  };
  const assertPath = (value, cwd = workspace) => {
    if (typeof value !== 'string' || !value || value.includes('\0') || /^[\\/]{2}/.test(value) || /^[a-z]:[^\\/]/i.test(value) || value.replace(/^[a-z]:[\\/]/i, '').includes(':')) throw new Error('jarvis_path_invalid');
    const target = path.resolve(cwd, value);
    if (!inside(workspace, target)) throw new Error('jarvis_path_outside_workspace');
    const segments = path.relative(workspace, target).split(path.sep).filter(Boolean);
    if (segments.some(segment => /[. ]$/.test(segment) || /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$/i.test(segment))) throw new Error('jarvis_windows_ambiguous_path');
    let part = workspace;
    for (const segment of segments) {
      part = path.join(part, segment);
      let info;
      try { info = fs.lstatSync(part); } catch (error) { if (error.code === 'ENOENT') break; throw error; }
      if (info.isSymbolicLink() || (info.isFile() && info.nlink > 1) || !inside(workspace, fs.realpathSync(part))) throw new Error('jarvis_path_alias_refused');
    }
    return target;
  };
  const assertTree = root => {
    const pending = [root]; let count = 0;
    while (pending.length) {
      const entry = pending.pop();
      if (++count > 10000) throw new Error('jarvis_search_scope_limit');
      const info = fs.lstatSync(entry);
      if (info.isSymbolicLink() || (info.isFile() && info.nlink > 1)) throw new Error('jarvis_path_alias_refused');
      if (info.isDirectory()) for (const child of fs.readdirSync(entry)) pending.push(path.join(entry, child));
    }
  };
  const writable = (config.writableRoots ?? [path.join(workspace, 'outputs')]).map(value => assertPath(value));
  const writePath = (value, cwd) => {
    const target = assertPath(value, cwd);
    if (!writable.some(root => inside(root, target))) throw new Error('jarvis_path_not_writable');
    return target;
  };
  const authorize = (exec, cwd = workspace) => {
    if (stopped) throw new Error('jarvis_web_repeated_denials_stop');
    if (blocked) throw new Error('jarvis_unknown_blocks_task');
    key(exec);
    assertPath(cwd);
    if (config.readOnlyContinuation === true && !READ_ONLY.has(exec.name)) throw new Error('jarvis_readonly_continuation_tool_denied');
    const args = exec.arguments;
    if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('jarvis_arguments_invalid');
    if (exec.name === INTERNAL_TOOL && trustedProbes.get(key(exec)) === hash(args)) return;
    if (FILES.has(exec.name)) {
      (exec.name === 'write' || exec.name === 'edit' ? writePath : assertPath)(args.file_path, cwd);
      return;
    }
    if (SEARCH.has(exec.name)) {
      const root = assertPath(args.path ?? cwd, cwd);
      for (const pattern of [args.pattern && exec.name === 'glob' ? args.pattern : undefined, args.glob].filter(v => v !== undefined)) {
        if (typeof pattern !== 'string' || path.isAbsolute(pattern) || /(^|[\\/])\.\.([\\/]|$)|:/.test(pattern)) throw new Error('jarvis_search_pattern_escape');
      }
      assertTree(root); return;
    }
    if (LOCAL.has(exec.name) || windows.has(exec.name) || office.has(exec.name)) return;
    if (desktopRawName(exec.name) !== null) {
      if (!desktop) throw new Error('jarvis_agent_desktop_scope_required');
      desktop.authorize(exec); return;
    }
    const browser = exec.name.startsWith('mcp__playwright-mcp__') ? exec.name.slice('mcp__playwright-mcp__'.length) : null;
    if (config.browserInteraction?.schema === 4 && browser === 'browser_snapshot' && args.target !== undefined
        && (typeof args.target !== 'string' || !/^(f\d+)?e\d+$/.test(args.target))) {
      throw new Error('jarvis_web_snapshot_ref_required: 读取整页请省略target；定向只接受eN/fNeN引用，不接受CSS/main。');
    }
    if (web && ACTIONS.has(browser)) { web.authorize(exec, browser); return; }
    if (BROWSER_READ.has(browser)) {
      if (args.filename !== undefined) writePath(args.filename, cwd);
      if (browser === 'browser_wait_for' && args.time !== undefined && (typeof args.time !== 'number' || args.time < 0 || args.time > 10)) throw new Error('jarvis_browser_wait_limit');
      return;
    }
    if (browser === 'browser_tabs' && args.action === 'list') return;
    if (browser === 'browser_navigate' || exec.name === 'web_fetch') {
      if (browser === 'browser_navigate' && args.url === 'about:blank' && trustedBlankCalls.has(key(exec))) return;
      if (web && (exec.name === 'web_fetch' || !Object.values(web.policy.profiles).some(profile => profile.start === args.url))) throw new Error('jarvis_web_start_navigation_required');
      const url = new URL(args.url);
      if (url.protocol !== 'https:' || url.username || url.password || url.port || !hosts.has(url.hostname.toLowerCase()) || /^(localhost|.*\.localhost|127\..*|0\..*|10\..*|192\.168\..*|169\.254\..*|172\.(1[6-9]|2\d|3[01])\..*)$/i.test(url.hostname) || url.hostname.includes(':')) throw new Error('jarvis_public_browser_host_not_authorized');
      return;
    }
    throw new Error('jarvis_tool_not_authorized');
  };
  const rpc = async (endpoint, body, signal) => {
    const response = await fetchImpl(new URL(endpoint, gateway), { method: 'POST',
      headers: { 'content-type': 'application/json', authorization: 'Bearer ' + token },
      body: JSON.stringify(body), signal: AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(config.rpcTimeoutMs ?? 30000)]) });
    if (!response.ok) throw new Error('jarvis_parent_rpc_failed_' + response.status);
    return response.json();
  };
  const lock = async () => {
    blocked = true;
    if (!fs.existsSync(path.join(evidence, 'blocked.json'))) durable(path.join(evidence, 'blocked.json'), { reason: 'tool_unknown', at: Date.now() });
    try { await rpc('/jarvis/block', { reason: 'tool_unknown' }); } catch { /* Local lock remains authoritative in this process. */ }
  };
  desktop = createAgentDesktopGuard(config, { rpc, evidence, lock });
  return {
    workspace, evidence, authorize, rpc, isBlocked: () => blocked, isStopped: () => stopped, lock,
    setWeb(value) { web = value; },
    desktopHealth: desktop ? (phase, signal) => desktop.health(phase, signal) : null,
    async withTrustedProbe(agent, callId, args, operation) {
      const identity = hash([String(agent.session.id), callId]);
      trustedProbes.set(identity, hash(args));
      try { return await operation(); } finally { trustedProbes.delete(identity); }
    },
    async withBlankPreflight(agent, callId, operation) {
      const identity = hash([String(agent.session.id), callId]);
      trustedBlankCalls.add(identity);
      try { return await operation(); } finally { trustedBlankCalls.delete(identity); }
    },
    async pre(exec, next, cwd = workspace) {
      try {
        authorize(exec, cwd);
        if (fs.existsSync(path.join(evidence, key(exec) + '.intent.json'))) throw new Error('jarvis_call_already_dispatched');
        const browser = exec.name.replace(/^mcp__playwright-mcp__/, '');
        if (web && ACTIONS.has(browser)) await web.prepare(exec, browser);
      } catch (error) {
        durable(path.join(evidence, randomUUID() + '.denied.json'), { name: exec.name, call_id: String(exec.callId), arguments: exec.arguments, reason: error.message });
        if (config.browserInteraction && exec.name.startsWith('mcp__playwright-mcp__')
            && error.message.startsWith('jarvis_web_') && !stopped) {
          consecutiveWebDenials++;
          if (consecutiveWebDenials >= 3) {
            stopped = true;
            durable(path.join(evidence, 'safe-stop.json'), { reason: 'web_repeated_denials',
              last_denial_effect_dispatched: false, denied_count: consecutiveWebDenials,
              completed_actions: completedWebActions, call_id: String(exec.callId), at: Date.now() });
          }
        }
        return { kind: 'deny', reason: error.message };
      }
      return next();
    },
    async execute(exec, next, cwd = workspace) {
      authorize(exec, cwd);
      const isDesktop = desktopRawName(exec.name) !== null;
      const isRead = READ_ONLY.has(exec.name) || (isDesktop && desktopReadOnly(exec.name));
      let desktopBefore;
      if (isDesktop) {
        try {
          desktopBefore = await desktop.before(exec);
          if (!desktopBefore.ok) throw Object.assign(new Error('jarvis_agent_desktop_parent_denied'), { parentDenial: desktopBefore });
        } catch (error) {
          const response = error.parentDenial ?? { ok: false, reason: error.message };
          durable(path.join(evidence, randomUUID() + '.denied.json'), { name: exec.name, call_id: exec.callId,
            arguments: exec.arguments, reason: error.message, agent_desktop_before: response, native_dispatched: false, unknown: false });
          return desktopDeniedResult(response);
        }
      }
      const stem = path.join(evidence, key(exec));
      durable(stem + '.intent.json', { name: exec.name, call_id: exec.callId, session_id: String(exec.agent.session.id), arguments: exec.arguments,
        requires_final: !isRead, at: Date.now(), ...(isDesktop ? { agent_desktop_before: desktopBefore,
          native_dispatch_planned: desktopBefore.noop_result === undefined } : {}) });
      awaitingFinal.set(exec.token, stem);
      let desktopAfterStarted = false;
      try {
        // Recheck after durable intent and immediately before the native body.
        authorize(exec, cwd);
        const browser = exec.name.replace(/^mcp__playwright-mcp__/, '');
        const webBefore = web && ACTIONS.has(browser) ? await web.before(exec, browser) : null;
        const result = isDesktop && desktopBefore.noop_result !== undefined ? desktopNoopResult(desktopBefore.noop_result) : await next();
        if (isDesktop && config.agentDesktop?.schema === 3) {
          durable(stem + '.native-return.json', { schema: 1, call_id: exec.callId, name: exec.name,
            result_sha256: hash([result.isError, result.value, result.error]), at: Date.now() });
        }
        const webVerification = web && exec.name.startsWith('mcp__playwright-mcp__') && exec.name !== INTERNAL_TOOL ? await web.after(exec, browser, result) : null;
        desktopAfterStarted = isDesktop;
        const desktopVerification = isDesktop ? await desktop.after(exec, result) : null;
        const unknown = isDesktop ? desktopVerification.unknown : !READ_ONLY.has(exec.name) && (result.isError === true || result.value?.state === 'unknown' || result.value?.effects === 'unknown' || result.value?.isError === true);
        if (isDesktop) desktopOutcomes.set(exec.token, { unknown, result_hash: hash([result.isError, result.value, result.error]) });
        durable(stem + '.result.json', { result, unknown, at: Date.now(),
          ...(webBefore ? { web_before: webBefore } : {}), ...(webVerification ? { web_verification: webVerification } : {}),
          ...(isDesktop ? { agent_desktop_before: desktopBefore, agent_desktop_verification: desktopVerification,
            native_dispatched: desktopBefore.noop_result === undefined, jarvis_noop: desktopBefore.noop_result !== undefined } : {}) });
        if (unknown) await lock();
        if (!unknown && webVerification && ACTIONS.has(browser)) {
          consecutiveWebDenials = 0; completedWebActions++;
        }
        return result;
      } catch (error) {
        let desktopVerification = null;
        if (isDesktop && !desktopAfterStarted) {
          const failure = { isError: true, exception: true, error: { name: error.name, message: error.message },
            content: [{ type: 'text', text: error.message }] };
          // The official MCP bridge throws on isError and retains the exact
          // JSON envelope in Error.message. Parent validation owns that proof.
          try { desktopVerification = await desktop.after(exec, failure); } catch { /* Missing proof locks below. */ }
        }
        const unknown = isDesktop ? desktopVerification?.unknown !== false : !READ_ONLY.has(exec.name);
        if (isDesktop) desktopOutcomes.set(exec.token, { unknown, exception: true });
        if (!fs.existsSync(stem + '.result.json')) {
          try { durable(stem + '.result.json', { unknown, error: { name: error.name, message: error.message }, at: Date.now(),
            ...(isDesktop ? { agent_desktop_before: desktopBefore, agent_desktop_verification: desktopVerification,
              native_dispatched: desktopBefore.noop_result === undefined } : {}) }); } catch { /* Pending intent is a persistent stop. */ }
        }
        if (unknown) await lock();
        throw error;
      }
    },
    final(exec, result) {
      const stem = awaitingFinal.get(exec.token);
      if (!stem) return;
      awaitingFinal.delete(exec.token);
      const desktopOutcome = desktopOutcomes.get(exec.token);
      desktopOutcomes.delete(exec.token);
      const unknown = desktopRawName(exec.name) !== null ? (!desktopOutcome || desktopOutcome.unknown
        || (!desktopOutcome.exception && desktopOutcome.result_hash !== hash([result.isError, result.value, result.error])))
        : !READ_ONLY.has(exec.name) && (result.isError === true || result.value?.state === 'unknown' || result.value?.effects === 'unknown' || result.value?.isError === true);
      if (unknown) blocked = true;
      try { durable(stem + '.final.json', { result, unknown, at: Date.now() }); }
      catch { blocked = true; }
      // Observer errors are contained upstream. Set the in-process stop before
      // any I/O/RPC, and retain the earlier intent/dispatch receipt as authority.
      if (blocked) void lock().catch(() => {});
    },
  };
}

export async function apply(ctx, config) {
  const moduleUrl = new URL(config.nativeExecutorModule);
  if (moduleUrl.protocol !== 'file:') throw new Error('jarvis_local_native_executor_required');
  const { NativeToolExecutor } = await import(moduleUrl.href);
  const boundary = createBoundary(config);
  const web = createWebInteraction(config, async (exec, operation, code) => {
    const callId = 'jarvis-web-probe-' + operation + '-' + randomUUID();
    const args = { code };
    return boundary.withTrustedProbe(exec.agent, callId, args, async () => {
      const batch = await ctx.tools.execute({ agent: exec.agent, signal: exec.signal, maxParallelToolCalls: 1,
        calls: [{ type: 'tool-call', id: callId, name: INTERNAL_TOOL, arguments: JSON.stringify(args) }] });
      if (batch.results.length !== 1 || boundary.isBlocked()) throw new Error('jarvis_web_probe_failed');
      return probeResult(batch.results[0].result);
    });
  });
  boundary.setWeb(web);
  const cwd = exec => exec.agent ? ctx.workingDirectory.get(exec.agent.session) : boundary.workspace;
  ctx.on('tools/pre-execute', (exec, next) => boundary.pre(exec, next, cwd(exec)), { prepend: true });
  ctx.on('tools/execute', (exec, next) => boundary.execute(exec, next, cwd(exec)), { prepend: true });
  ctx.on('tools/result', (exec, result) => boundary.final(exec, result), { prepend: true });
  ctx.on('agent/created', ({ agent }) => {
    installToolSurface(agent, config, new NativeToolExecutor(agent.ctx, () => 1), value => {
      durable(path.join(boundary.evidence, randomUUID() + '.tool-surface.json'), {
        schema: 1, read_only_continuation: config.readOnlyContinuation === true,
        ...value, original_sha256: hash(value.original_schemas), selected_sha256: hash(value.selected_schemas),
      });
    }, boundary.isBlocked);
    if (web) {
      const health = async (phase, signal) => {
        if (boundary.isStopped()) throw new Error('jarvis_web_repeated_denials_stop');
        const callId = 'jarvis-web-' + phase + '-' + randomUUID();
        try {
          const result = await web.health({ agent, signal, callId }, phase === 'final');
          durable(path.join(boundary.evidence, randomUUID() + '.web-' + phase + '.json'), {
            schema: 1, phase, call_id: callId, session_id: String(agent.session.id), result });
        } catch (error) { await boundary.lock(); throw error; }
      };
      agent.ctx.on('agent/request', async (event, next) => { await health('model', event.signal); return next(); }, { prepend: true });
      agent.ctx.on('agent/turn-stopping', event => health('final', event.signal));
    }
    if (boundary.desktopHealth) {
      agent.ctx.on('agent/request', async (event, next) => { await boundary.desktopHealth('model', event.signal); return next(); }, { prepend: true });
      agent.ctx.on('agent/turn-stopping', event => boundary.desktopHealth('final', event.signal));
    }
  });
  ctx.on('llm/stream', (_options, next) => {
    if (boundary.isStopped()) throw new Error('jarvis_web_repeated_denials_stop');
    if (boundary.isBlocked()) throw new Error('jarvis_unknown_blocks_model');
    return next();
  }, { prepend: true });
  for (const spec of config.windowsTools ?? []) ctx.tools.register({ ...spec,
    output: { schema: {}, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    execute: (args, exec) => boundary.rpc('/jarvis/windows', { name: spec.name, arguments: args, call_id: String(exec.callId) }, exec.signal),
  });
  for (const spec of config.officeTools ?? []) ctx.tools.register({ ...spec,
    output: { schema: {}, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    execute: (args, exec) => boundary.rpc('/jarvis/office', { name: spec.name, arguments: args, call_id: String(exec.callId) }, exec.signal),
  });
  durable(path.join(boundary.evidence, randomUUID() + '.startup.json'), { workspace: boundary.workspace,
    read_only_continuation: config.readOnlyContinuation === true,
    windows_tools: (config.windowsTools ?? []).map(v => v.name), blocked: boundary.isBlocked() });
  ctx.provide('jarvisBoundary', {
    isBlocked: boundary.isBlocked,
    async preflightBrowser(agent, signal) {
      const callId = 'jarvis-browser-preflight-' + randomUUID();
      return boundary.withBlankPreflight(agent, callId, async () => {
        const batch = await ctx.tools.execute({ agent, signal, maxParallelToolCalls: 1,
          calls: [{ type: 'tool-call', id: callId, name: 'mcp__playwright-mcp__browser_navigate', arguments: JSON.stringify({ url: 'about:blank' }) }] });
        const result = batch.results[0]?.result;
        if (batch.results.length !== 1 || !result || result.isError || boundary.isBlocked()) throw new Error('jarvis_browser_preflight_failed');
        durable(path.join(boundary.evidence, randomUUID() + '.browser-preflight.json'), { passed: true,
          session_id: String(agent.session.id), call_id: callId, url: 'about:blank', result });
        if (web) await web.install({ agent, signal, callId });
      });
    },
  });
}
