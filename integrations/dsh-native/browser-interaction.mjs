/** Fixed internal probes around the original MCP snapshot/click/type tools.
 * No probe tool or executable source is accepted from a model argument.
 */
import { createHash } from 'node:crypto';

export const WEB_MODE = 'public_search_navigation';
export const INTERNAL_TOOL = 'mcp__playwright-mcp__browser_run_code_unsafe';
export const ACTIONS = new Set(['browser_type', 'browser_click']);
const sha = value => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const SECRET = /https?:\/\/|www\.|sk-[A-Za-z0-9]|(?:password|passwd|api.?key|secret|token|credential|验证码|密码|密钥)\s*[:=]/i;

export function validateInteraction(config) {
  const value = config.browserInteraction;
  if (value === undefined) return null;
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).sort().join(',') !== 'dom,mode,profiles,schema,task'
      || ![1, 2, 3, 4].includes(value.schema) || value.mode !== WEB_MODE || typeof value.task !== 'string' || !value.task.trim()
      || typeof value.dom !== 'string' || !value.dom.startsWith('({registry,query,target,site,profile,search,read,discover_form,discover_target})=>{')
      || !value.profiles || !Object.keys(value.profiles).length
      || Object.keys(value.profiles).some(site => !['python_docs','python_org','pandas_docs','django_docs'].includes(site))
      || config.readOnlyContinuation === true || (config.windowsTools ?? []).length || (config.officeTools ?? []).length) throw new Error('jarvis_web_interaction_config_invalid');
  const hosts = new Set(config.allowedBrowserHosts ?? []);
  if (hosts.size !== Object.keys(value.profiles).length || Object.values(value.profiles).some(profile => !hosts.has(new URL(profile.start).hostname))) throw new Error('jarvis_web_interaction_hosts_invalid');
  return value;
}

export function validateActionArguments(name, args, task) {
  const allowed = name === 'browser_type' ? ['element','target','text','submit','slowly'] : ['element','target','button','doubleClick','modifiers'];
  if (Object.keys(args).some(key => !allowed.includes(key)) || typeof args.target !== 'string' || !/^(f\d+)?e\d+$/.test(args.target)
      || args.element !== undefined && (typeof args.element !== 'string' || args.element.length > 300)) throw new Error('jarvis_web_native_ref_required');
  if (name === 'browser_type') {
    if (typeof args.text !== 'string' || !args.text.trim() || args.text !== args.text.trim() || args.text.length > 120
        || !task.includes(args.text) || SECRET.test(args.text) || /[\x00-\x1f\x7f]/.test(args.text)
        || args.slowly !== undefined && args.slowly !== false || args.submit !== undefined && typeof args.submit !== 'boolean') throw new Error('jarvis_web_query_rejected');
  } else if (args.button !== undefined && args.button !== 'left' || args.doubleClick !== undefined && args.doubleClick !== false
      || args.modifiers !== undefined && (!Array.isArray(args.modifiers) || args.modifiers.length)) throw new Error('jarvis_web_click_variant_rejected');
}

export function nativeText(result) {
  const content = result?.value?.content ?? result?.content;
  if (!Array.isArray(content)) throw new Error('jarvis_web_native_result_missing');
  return content.filter(part => part.type === 'text' && typeof part.text === 'string').map(part => part.text).join('\n');
}

export function probeResult(result) {
  if (result?.isError) throw new Error('jarvis_web_probe_failed');
  const text = nativeText(result);
  const match = /(?:^|\n)### Result\n([\s\S]*?)(?:\n### |$)/.exec(text);
  if (!match) throw new Error('jarvis_web_probe_result_missing');
  const value = JSON.parse(match[1].trim());
  if (value?.ok !== true) throw new Error(value?.code ?? 'jarvis_web_probe_rejected');
  return value;
}

// This function is serialized, with only trusted configuration and bounded
// JSON arguments inserted. It executes in MCP's server VM, never in model code.
async function fixedProbe(page, payload) {
  const fail = code => { throw new Error(code); };
  const { operation, policy, gateway, args = {}, refs = [] } = payload;
  let state = page.__jarvisPublicGuard;
  if (operation === 'install') {
    if (state) fail('jarvis_web_guard_already_installed');
    state = { locked: false, finished: false, query: '', searched: false, refs: new Map(), documents: new Map(), registry: null, url: '', requests: 0, approved: null };
    page.__jarvisPublicGuard = state;
    // A short-lived capability authorizes only this run's bounded GET endpoint.
    // The internal call has no model log/history and the listening port closes
    // with the run. No host credential or model API key is present here.
    const localToken = payload.local_token;
    if (typeof localToken !== 'string' || localToken.length < 16) fail('jarvis_web_local_token_missing');
    await page.context().addInitScript(() => {
      const proto = Object.getPrototypeOf(navigator);
      Object.defineProperty(proto, 'serviceWorker', { value: undefined, configurable: false });
    });
    await page.context().routeWebSocket('**/*', socket => { state.locked = true; socket.close(); });
    page.context().on('page', popup => { if (popup !== page) { state.locked = true; void popup.close(); } });
    page.on('download', download => { state.locked = true; void download.cancel(); });
    page.on('dialog', dialog => { state.locked = true; void dialog.dismiss(); });
    page.on('framenavigated', frame => { if (frame === page.mainFrame()) { state.refs.clear(); state.registry = null; state.url = ''; } });
    await page.context().route('**/*', async route => {
      const request = route.request();
      const navigation = request.isNavigationRequest();
      if (state.finished) { await route.abort(); return; }
      if (state.locked || request.method() !== 'GET' || navigation && request.frame() !== page.mainFrame()) {
        if (request.method() !== 'GET' || navigation) state.locked = true;
        await route.abort(); return;
      }
      try {
        const response = await page.context().request.post(gateway + '/jarvis/web', {
          headers: { authorization: 'Bearer ' + localToken },
          data: { url: request.url(), resource: request.resourceType(), navigation },
          timeout: 18000, maxRedirects: 0, maxRetries: 0,
        });
        const buffer = await response.body();
        const value = JSON.parse(buffer.toString('utf8'));
        if (!response.ok() || value.ok !== true || value.status !== 200 || Object.keys(value.headers ?? {}).some(key => key.toLowerCase() === 'location')) {
          if (navigation) state.locked = true;
          await route.abort(); return;
        }
        state.requests++;
        if (navigation) state.documents.set(request.url(), { content_url: value.effective_url ?? request.url(),
          request_id: value.request_id, request_sequence: state.requests });
        await route.fulfill({ status: value.status, headers: value.headers, body: buffer.constructor.from(value.body, 'base64') });
      } catch { state.locked = true; await route.abort().catch(() => {}); }
    });
    return { ok: true, operation, policy_sha256: payload.policy_sha256 };
  }
  if (!state || state.locked || state.finished) fail('jarvis_web_guard_locked');
  const url = page.url();
  if (operation === 'health' || operation === 'final') {
    if (operation === 'final') { state.finished = true; state.refs.clear(); }
    return { ok: true, operation, url, content_url: state.documents.get(url.split('#')[0])?.content_url ?? url,
      document_request_id: state.documents.get(url.split('#')[0])?.request_id ?? null, requests: state.requests, finished: state.finished };
  }
  const site = await page.evaluate(({ url, profiles }) => {
    const host = new URL(url).hostname;
    return Object.keys(profiles).find(name => new URL(profiles[name].start).hostname === host);
  }, { url, profiles: policy.profiles });
  if (!site) fail('jarvis_web_page_host_rejected');
  const profile = policy.profiles[site];
  if (!state.registry || state.url !== url) {
    state.registry = await page.evaluateHandle(() => ({ ids: new WeakMap(), next: 0 }));
    state.url = url; state.refs.clear();
  }
  const query = operation === 'prepare' && args.text !== undefined ? args.text : state.query;
  const dom = operation === 'verify' ? null : await page.evaluate(({ source, args }) => (0, eval)(source)(args), {
    source: policy.dom, args: { registry: state.registry, query, target: '', site, profile,
      search: 'https://' + profile.start.split('/')[2] + profile.search,
      read: false, discover_form: !state.searched, discover_target: state.searched },
  });
  if (dom && (dom.ambiguous_controls || dom.controls_overflow)) fail('jarvis_web_form_ambiguous');
  if (operation === 'snapshot') {
    state.refs.clear();
    for (const ref of refs) {
      try {
        const identity = await page.locator('aria-ref=' + ref).evaluate((el, registry) => registry.ids.get(el), state.registry);
        const control = dom.controls.find(control => control.identity === identity);
        if (control) {
          const handle = await page.locator('aria-ref=' + ref).elementHandle();
          try {
            if (handle && await handle.ownerFrame() === page.mainFrame()) state.refs.set(ref, { ...control, observed: Date.now() });
          } finally { await handle?.dispose(); }
        }
      } catch { /* A stale/irrelevant native ref is never a capability. */ }
    }
    return { ok: true, operation, url, controls: [...state.refs].map(([ref, control]) => ({ ref, ...control })), requests: state.requests };
  }
  if (operation === 'prepare') {
    const observed = state.refs.get(args.target);
    if (!observed || Date.now() - observed.observed > 45000) fail('jarvis_web_fresh_snapshot_required');
    const identity = await page.locator('aria-ref=' + args.target).evaluate((el, registry) => registry.ids.get(el), state.registry);
    const control = dom.controls.find(control => control.identity === identity && control.kind === observed.kind);
    if (!control || identity !== observed.identity || control.selector !== observed.selector
        || control.target_url !== observed.target_url) fail('jarvis_web_control_changed');
    const handle = await page.locator('aria-ref=' + args.target).elementHandle();
    try {
      if (!handle || await handle.ownerFrame() !== page.mainFrame()) fail('jarvis_web_main_document_required');
    } finally { await handle?.dispose(); }
    const unsafe = await page.locator('aria-ref=' + args.target).evaluate(el => {
      const fields = el.form ? Array.from(el.form.elements) : [el];
      return fields.some(field => ['password','file','email','tel'].includes(field.type)
        || /password|passwd|secret|token|api.?key|credential|cvv|otp|username|credit-card|cc-|one-time/i.test(
          [field.name, field.id, field.getAttribute('autocomplete'), field.getAttribute('aria-label')].join(' ')));
    });
    if (unsafe) fail('jarvis_web_sensitive_form_rejected');
    if (payload.action === 'browser_type' && (control.kind !== 'input' || args.submit && profile.submit !== 'enter')) fail('jarvis_web_search_input_required');
    if (payload.action === 'browser_click' && !(control.kind === 'submit' && control.value_matches && state.query || control.kind === 'target' && state.query)) fail('jarvis_web_safe_click_required');
    const canonical = control.kind === 'target' && policy.schema >= 2 && site === 'python_org' && !control.target_url.endsWith('/') ? control.target_url + '/' : control.target_url;
    state.approved = { action: payload.action, args, kind: control.kind, url, target_url: control.target_url ?? null,
      canonical_target: canonical ?? null, before_requests: state.requests };
    return { ok: true, operation, ...state.approved, identity };
  }
  if (operation === 'verify') {
    const approved = state.approved;
    state.approved = null; state.refs.clear();
    if (!approved || approved.action !== payload.action) fail('jarvis_web_approval_missing');
    if (approved.action === 'browser_type' && !approved.args.submit) {
      const value = await page.locator('aria-ref=' + approved.args.target).inputValue();
      if (value !== approved.args.text || page.url() !== approved.url) fail('jarvis_web_fill_unverified');
      state.query = value;
      state.searched = false;
    } else {
      if (approved.action === 'browser_type') state.query = approved.args.text;
      const valid = await page.evaluate(({ url, profile, query, target }) => {
        const parsed = new URL(url), start = new URL(profile.start);
        if (parsed.origin !== start.origin) return false;
        if (target) return parsed.origin + parsed.pathname === target && !parsed.search;
        const pairs = [...parsed.searchParams];
        return parsed.pathname === profile.search && pairs.length === Object.keys(profile.fixed).length + 1
          && parsed.searchParams.get('q') === query && Object.entries(profile.fixed).every(([k,v]) => parsed.searchParams.get(k) === v);
      }, { url: page.url(), profile, query: state.query, target: approved.target_url });
      if (!valid || state.requests <= approved.before_requests) fail('jarvis_web_navigation_unverified');
      const document = state.documents.get(page.url().split('#')[0]);
      if (!document || document.request_sequence <= approved.before_requests
          || approved.target_url && document.content_url !== approved.canonical_target) fail('jarvis_web_content_transport_unverified');
      state.searched = true;
    }
    if (state.locked) fail('jarvis_web_guard_locked');
    return { ok: true, operation, action: approved.action, kind: approved.kind, url: page.url(),
      content_url: state.documents.get(page.url().split('#')[0])?.content_url ?? page.url(),
      document_request_id: state.documents.get(page.url().split('#')[0])?.request_id ?? null, query: state.query, requests: state.requests };
  }
  fail('jarvis_web_probe_operation_rejected');
}

export function probeCode(policy, gateway, operation, details = {}) {
  return `async page => (${fixedProbe.toString()})(page, ${JSON.stringify({ operation, policy, policy_sha256: sha(policy), gateway, ...details })})`;
}

export function createWebInteraction(config, runProbe, { token = process.env.JARVIS_DSH_WEB_TOKEN } = {}) {
  const policy = validateInteraction(config);
  if (!policy) return null;
  let snapshot = null;
  const probe = (exec, operation, details = {}) => runProbe(exec, operation, probeCode(policy, config.gatewayUrl, operation, {
    parent_call_id: exec.callId, ...(operation === 'install' ? { local_token: token } : {}), ...details }));
  return {
    policy,
    async install(exec) { await probe(exec, 'install'); },
    async health(exec, final = false) { return probe(exec, final ? 'final' : 'health'); },
    authorize(exec, browser) {
      validateActionArguments(browser, exec.arguments, policy.task);
      if (!snapshot || snapshot.session !== String(exec.agent.session.id) || Date.now() - snapshot.at > 45000
          || !snapshot.controls.some(control => control.ref === exec.arguments.target)) throw new Error('jarvis_web_fresh_snapshot_required');
    },
    async prepare(exec, browser) { return probe(exec, 'prepare', { action: browser, args: exec.arguments }); },
    async before(exec, browser) {
      const source = snapshot;
      const value = await probe(exec, 'prepare', { action: browser, args: exec.arguments });
      snapshot = null;
      return { ...value, snapshot_call_id: source.call_id };
    },
    async after(exec, browser, result) {
      if (result.isError) return null;
      if (browser === 'browser_snapshot') {
        const text = nativeText(result);
        const refs = [...new Set([...text.matchAll(/\[ref=((?:f\d+)?e\d+)\]/g)].map(match => match[1]))];
        if (refs.length > 512) throw new Error('jarvis_web_snapshot_ref_limit');
        const value = await probe(exec, 'snapshot', { refs });
        snapshot = { session: String(exec.agent.session.id), at: Date.now(), call_id: exec.callId, controls: value.controls };
        return { ...value, snapshot_call_id: exec.callId };
      }
      if (ACTIONS.has(browser)) return probe(exec, 'verify', { action: browser });
      if (browser === 'browser_navigate') {
        snapshot = null;
        if (exec.arguments.url === 'about:blank') return null;
      }
      return probe(exec, 'health');
    },
  };
}
