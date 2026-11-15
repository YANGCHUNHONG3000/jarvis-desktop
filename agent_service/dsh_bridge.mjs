/** Pinned upstream DSH agent-loop; parent owns every model/tool side effect. */
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';
import { resolve, join } from 'node:path';
import { syncBuiltinESMExports } from 'node:module';
import net from 'node:net';
import tls from 'node:tls';
import http from 'node:http';
import https from 'node:https';
import http2 from 'node:http2';
import dgram from 'node:dgram';
import dns from 'node:dns';

const PROTOCOL = 'jarvis-dsh-v1';
const VERSION = '0.2.2-rc.1';
const MAX_LINE = 2 * 1024 * 1024;
const TOOL_NAMES = new Set(['desktop_observe', 'desktop_step', 'office_observe', 'office_edit']);
const denyNetwork = () => { throw new Error('DSH child network disabled; use parent stdio transport'); };
globalThis.fetch = denyNetwork;
globalThis.WebSocket = denyNetwork;
globalThis.EventSource = denyNetwork;
for (const [module, names] of [[net, ['connect', 'createConnection', 'createServer']], [tls, ['connect', 'createServer']],
  [http, ['request', 'get', 'createServer']], [https, ['request', 'get', 'createServer']],
  [http2, ['connect', 'createServer', 'createSecureServer']], [dgram, ['createSocket']]]) {
  for (const name of names) module[name] = denyNetwork;
}
// Network constructors are also blocked before any upstream module is evaluated.
net.Socket.prototype.connect = denyNetwork;
net.Server.prototype.listen = denyNetwork;
// c-ares DNS requests do not necessarily pass through net.Socket. Block the
// complete callback/promise query surface, including separately created resolvers.
for (const target of [dns, dns.promises, dns.Resolver.prototype, dns.promises.Resolver.prototype]) {
  for (const name of Object.getOwnPropertyNames(target)) {
    if (/^(?:lookup|resolve|reverse)/.test(name) && typeof target[name] === 'function') target[name] = denyNetwork;
  }
}
syncBuiltinESMExports();

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const pending = new Map();
let seq = 0;
let started = false;
let initResolve, initReject;
const initialized = new Promise((yes, no) => { initResolve = yes; initReject = no; });
function send(message) {
  const line = JSON.stringify({ protocol: PROTOCOL, ...message });
  if (Buffer.byteLength(line, 'utf8') > MAX_LINE) throw new Error('DSH wire output exceeds limit');
  process.stdout.write(`${line}\n`);
}
input.on('line', line => {
  try {
    if (Buffer.byteLength(line, 'utf8') > MAX_LINE) throw new Error('DSH wire input exceeds limit');
    const message = JSON.parse(line);
    if (message.protocol !== PROTOCOL) throw new Error('DSH protocol mismatch');
    if (!started) {
      if (message.kind !== 'init') throw new Error('DSH first message must be init');
      started = true;
      initResolve(message);
      return;
    }
    if (message.kind !== 'response' || !pending.has(message.id)) throw new Error('DSH unmatched response');
    const { resolve: yes, reject: no } = pending.get(message.id);
    pending.delete(message.id);
    if (message.ok === true) yes(message.result);
    else no(new Error(`${message.error?.code ?? 'PARENT_ERROR'}: ${message.error?.message ?? 'parent rejected request'}`));
  } catch (error) {
    initReject(error);
    for (const waiter of pending.values()) waiter.reject(error);
    pending.clear();
    send({ kind: 'fatal', error: String(error.message ?? error) });
    process.exitCode = 1;
    input.close();
  }
});
input.on('close', () => {
  const error = new Error('DSH parent transport closed');
  initReject(error);
  for (const waiter of pending.values()) waiter.reject(error);
  pending.clear();
});
function rpc(kind, payload) {
  const id = `dsh-${++seq}`;
  return new Promise((yes, no) => {
    pending.set(id, { resolve: yes, reject: no });
    try { send({ kind: 'request', id, request_kind: kind, payload: { ...payload, request_id: id } }); }
    catch (error) { pending.delete(id); no(error); }
  });
}

let context;
try {
  const init = await initialized;
  if (typeof init.task !== 'string' || !init.task || init.task.length > 20000) throw new Error('DSH invalid task');
  if (typeof init.system !== 'string' || init.system.length > 30000) throw new Error('DSH invalid system');
  if (typeof init.model !== 'string' || !init.model || init.model.length > 100) throw new Error('DSH invalid model');
  if (!Number.isInteger(init.max_steps) || init.max_steps < 1 || init.max_steps > 8) throw new Error('DSH max_steps must be 1..8');
  if (!Array.isArray(init.tool_specs) || init.tool_specs.length < 1 || init.tool_specs.length > TOOL_NAMES.size) throw new Error('DSH invalid tool catalog');
  const names = init.tool_specs.map(tool => tool.name);
  if (new Set(names).size !== names.length || names.some(name => !TOOL_NAMES.has(name))) throw new Error('DSH forbidden tool catalog');
  const runtime = resolve(process.argv[2]);
  const load = async name => import(pathToFileURL(join(runtime, 'node_modules', '@deepseek-ai', name, 'lib', 'index.js')).href);
  const [{ Context }, llm, session, projection, prompt, tools, agents, loop, executor] = await Promise.all([
    load('cordis'), load('dsh-llm'), load('dsh-session'), load('dsh-session-projection'),
    load('dsh-system-prompt'), load('dsh-tools'), load('dsh-agent'), load('dsh-agent-loop'), load('dsh-tool-executor-native'),
  ]);
  let modelCalls = 0;
  let toolCalls = 0;
  class ParentAdapter extends llm.LlmAdapter {
    async resolveModel(provider, model) { return { provider, id: model, name: model }; }
    async *stream(options) {
      if (modelCalls >= init.max_steps) throw new Error('DSH model step limit reached');
      modelCalls += 1;
      const result = await rpc('model', {
        provider: 'jarvis', model: init.model,
        messages: options.messages, tools: options.tools ?? [],
      });
      const turn = result?.turn;
      if (!turn || !['text', 'tool_call'].includes(turn.type)) throw new Error('DSH invalid parent model turn');
      let block;
      if (turn.type === 'text') {
        if (typeof turn.text !== 'string' || turn.text.length > 30000) throw new Error('DSH invalid text turn');
        block = { type: 'text', text: turn.text };
      } else {
        if (typeof turn.id !== 'string' || !turn.id || turn.id.length > 128 || !TOOL_NAMES.has(turn.name)
          || !turn.arguments || typeof turn.arguments !== 'object' || Array.isArray(turn.arguments)) throw new Error('DSH invalid tool turn');
        block = { type: 'tool-call', id: llm.ToolCallId(turn.id), name: turn.name, arguments: JSON.stringify(turn.arguments) };
      }
      yield { type: 'block-start', index: 0, blockType: block.type };
      yield { type: 'block-end', index: 0, block };
      if (result.usage) {
        const usage = { inputTokens: result.usage.inputTokens ?? result.usage.prompt_tokens ?? 0,
          outputTokens: result.usage.outputTokens ?? result.usage.completion_tokens ?? 0 };
        if (Object.values(usage).some(v => !Number.isSafeInteger(v) || v < 0)) throw new Error('DSH invalid usage');
        yield { type: 'usage', usage };
      }
      yield { type: 'finish', reason: { kind: turn.type === 'tool_call' ? 'tool-calls' : 'stop' } };
    }
  }
  context = new Context();
  await context.plugin(llm.default);
  await context.plugin(session.default);
  await context.plugin(projection.default);
  await context.plugin(prompt.default, { includeHarnessIdentity: false, includeRuntimeContext: false, personaPrefix: init.system });
  await context.plugin(tools.default);
  await context.plugin(executor);
  await context.plugin(agents.default);
  await context.plugin(loop.default, { agents: [], maxParallelToolCalls: 1 });
  context.llm.registerAdapter(['jarvis'], new ParentAdapter());
  for (const specification of init.tool_specs) {
    tools.assertObjectJsonSchema(specification.parameters);
    context.tools.register({
      name: specification.name,
      description: specification.description,
      parameters: specification.parameters,
      output: { schema: {}, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
      async execute(args, exec) {
        const violations = tools.validateJsonSchemaValue(specification.parameters, args);
        if (violations.length) throw new Error(`DSH tool argument schema: ${violations.join('; ')}`);
        toolCalls += 1;
        return rpc('tool', { name: specification.name, arguments: args, call_id: String(exec.callId) });
      },
    });
  }
  const errors = [];
  context.on('agent/error', ({ error }) => errors.push(String(error.message ?? error)));
  const agent = await context.agentLoop.create(session.SessionId(init.session_id ?? 'jarvis-dsh-isolation'), {
    provider: 'jarvis', model: init.model, maxTokens: 1024,
  });
  const idle = new Promise(resolveIdle => {
    const dispose = context.on('agent/status', ({ agent: subject, status }) => {
      if (subject === agent && status === 'idle') { dispose(); resolveIdle(); }
    });
  });
  agent.followup(llm.createUserMessage({ content: [{ type: 'text', text: init.task }], source: { kind: 'user' } }));
  await idle;
  const events = agent.session.snapshotEvents();
  const last = events.filter(event => event.type === 'assistant/message').at(-1);
  const answer = last?.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('\n') ?? '';
  const reason = events.filter(event => event.type === 'turn/end').at(-1)?.data.reason;
  send({ kind: 'finished', status: errors.length || reason?.kind !== 'completed' ? 'failed' : 'completed',
    upstream_version: VERSION, model_calls: modelCalls, tool_calls: toolCalls, answer, errors,
    turn_end: reason, session_events: events });
} catch (error) {
  send({ kind: 'fatal', error: String(error.message ?? error) });
  process.exitCode = 1;
} finally {
  if (context) await context.fiber.dispose();
  input.close();
}
