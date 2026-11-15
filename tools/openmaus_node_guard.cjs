'use strict';
// Privilege reduction for the inspected, pinned upstream. This is not an OS
// sandbox for hostile JavaScript. Loaded before any upstream ESM is evaluated.
const {syncBuiltinESMExports} = require('node:module');
const crypto = require('node:crypto');
const net = require('node:net');
const http = require('node:http');
const https = require('node:https');
const tls = require('node:tls');
const dns = require('node:dns');
const dgram = require('node:dgram');
const cp = require('node:child_process');
const workers = require('node:worker_threads');
const inspector = require('node:inspector');
const http2 = require('node:http2');
const fs = require('node:fs');
const path = require('node:path');
const {Readable} = require('node:stream');

function fail(reason) {
  const error = new Error('jarvis_openmaus_guard:' + reason);
  error.code = 'ERR_JARVIS_OPENMAUS_GUARD';
  throw error;
}
function port(raw) {
  if (!/^[0-9]{4,5}$/.test(raw || '')) fail('configuration');
  const value = Number(raw);
  if (value < 1024 || value > 65535) fail('configuration');
  return value;
}
const gatewayPort = port(process.env.JARVIS_OMB_GATEWAY_PORT);
const harnessPort = port(process.env.JARVIS_OMB_HARNESS_PORT);
const token = process.env.JARVIS_OMB_CONTROL_TOKEN;
if (gatewayPort === harnessPort || !token || token.length < 32 || token.length > 256) fail('configuration');
if (!process.permission || process.permission.has('child') || process.permission.has('worker') ||
    process.permission.has('addons') || process.execArgv.some(arg => /^--(?:inspect|allow-child|allow-worker|allow-addons|allow-wasi|allow-ffi)/.test(arg))) {
  fail('permission_flags');
}

function lock(object, name, value) {
  Object.defineProperty(object, name, {value, enumerable: true, configurable: false, writable: false});
}
function deny() { fail('operation_denied'); }
for (const name of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork']) lock(cp, name, deny);
lock(workers, 'Worker', class DeniedWorker { constructor() { deny(); } });
for (const name of ['open', 'connect', 'Session']) if (name in inspector) lock(inspector, name, deny);
lock(process, 'dlopen', deny);
if ('_debugProcess' in process) lock(process, '_debugProcess', deny);
lock(dgram, 'createSocket', deny);
lock(tls, 'connect', deny);
lock(tls, 'createServer', deny);
lock(https, 'createServer', deny);
lock(http2, 'connect', deny);
lock(http2, 'createServer', deny);
lock(http2, 'createSecureServer', deny);
lock(dns, 'Resolver', class DeniedResolver { constructor() { deny(); } });
lock(dns.promises, 'Resolver', class DeniedResolver { constructor() { deny(); } });
// Symlinks and junctions are never created. The inspected lease/environment-id
// publishers need one synchronous hardlink from a newly created own-state file.
for (const name of ['symlink', 'symlinkSync', 'link']) lock(fs, name, deny);
for (const name of ['symlink', 'link']) lock(fs.promises, name, deny);
const canonicalHome = fs.realpathSync(process.env.USERPROFILE || '');
const folded = value => process.platform === 'win32' ? value.toLowerCase() : value;
const withinHome = value => {
  const relative = path.relative(folded(canonicalHome), folded(value));
  return relative !== '' && relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
};
function ownPath(value, source) {
  if (typeof value !== 'string' || !path.isAbsolute(value) || value.includes('\0')) fail('hardlink_path');
  const resolved = path.resolve(value);
  if (!withinHome(resolved)) fail('hardlink_path');
  // Reject aliases (including a junction/symlink whose target is also inside).
  const relative = path.relative(canonicalHome, resolved).split(path.sep);
  let cursor = canonicalHome;
  for (let i = 0; i < relative.length; i++) {
    cursor = path.join(cursor, relative[i]);
    try {
      const stat = fs.lstatSync(cursor);
      if (stat.isSymbolicLink() || (!stat.isDirectory() && i < relative.length - 1) ||
          (i === relative.length - 1 && source && !stat.isFile())) fail('hardlink_reparse');
      if (folded(fs.realpathSync(cursor)) !== folded(cursor)) fail('hardlink_reparse');
    } catch (error) {
      if (!source && i === relative.length - 1 && error.code === 'ENOENT') break;
      throw error;
    }
  }
  const canonical = source ? fs.realpathSync(resolved) : path.join(fs.realpathSync(path.dirname(resolved)), path.basename(resolved));
  if (!withinHome(canonical)) fail('hardlink_path');
  return canonical;
}
// Existing/replaced files (including otherwise unobservable reparse metadata)
// cannot become a hardlink source: record only regular files this guarded
// process itself just created and compare their identity again before linking.
const createdFiles = new Map();
function absentOwnFile(file) {
  if (typeof file !== 'string' || !path.isAbsolute(file) || !withinHome(path.resolve(file))) return false;
  try { fs.lstatSync(file); return false; } catch (error) { return error.code === 'ENOENT'; }
}
function rememberCreated(file) {
  const canonical = ownPath(file, true), stat = fs.lstatSync(canonical);
  createdFiles.set(folded(canonical), [stat.dev, stat.ino, stat.birthtimeMs]);
}
const openSync = fs.openSync;
lock(fs, 'openSync', function (file, flags, mode) {
  const absent = absentOwnFile(file);
  const fd = openSync.apply(this, arguments);
  if (absent) rememberCreated(file);
  return fd;
});
const writeFileSync = fs.writeFileSync;
lock(fs, 'writeFileSync', function (file) {
  const absent = absentOwnFile(file);
  const result = writeFileSync.apply(this, arguments);
  if (absent) rememberCreated(file);
  return result;
});
const linkSync = fs.linkSync;
lock(fs, 'linkSync', function (source, destination) {
  const from = ownPath(source, true), to = ownPath(destination, false);
  const identity = createdFiles.get(folded(from)), stat = fs.lstatSync(from);
  if (!identity || !stat.isFile() || stat.isSymbolicLink() ||
      identity.some((value, index) => value !== [stat.dev, stat.ino, stat.birthtimeMs][index])) fail('hardlink_source');
  return linkSync.call(this, from, to);
});
// The allowlist uses numeric loopback, so no DNS resolution is ever needed.
for (const name of ['resolve', 'resolve4', 'resolve6', 'resolveAny', 'reverse', 'lookupService',
                    'resolveCaa', 'resolveCname', 'resolveMx', 'resolveNaptr', 'resolveNs', 'resolvePtr',
                    'resolveSoa', 'resolveSrv', 'resolveTxt']) {
  if (name in dns) lock(dns, name, deny);
  if (name in dns.promises) lock(dns.promises, name, deny);
}
// Node's listen implementation calls dns.lookup even for an IPv4 literal.
// Synthesize that one numeric answer; never call DNS, accept localhost, or
// translate another host into loopback. The independent connect/listen guards
// still enforce the exact permitted ports and binding address.
function loopbackLookup(host, options) {
  if (host !== '127.0.0.1' || (typeof options === 'number' && ![0, 4].includes(options)) ||
      (options?.family !== undefined && ![0, 4].includes(options.family))) fail('dns');
  const one = {address: '127.0.0.1', family: 4};
  return options?.all ? [one] : one;
}
lock(dns, 'lookup', function (host, options, callback) {
  if (typeof options === 'function') { callback = options; options = undefined; }
  if (typeof callback !== 'function') fail('dns');
  const answer = loopbackLookup(host, options);
  process.nextTick(() => Array.isArray(answer) ? callback(null, answer) : callback(null, answer.address, answer.family));
});
lock(dns.promises, 'lookup', async function (host, options) { return loopbackLookup(host, options); });

function address(host, rawPort) {
  if (host !== '127.0.0.1' || ![gatewayPort, harnessPort].includes(Number(rawPort))) fail('network');
}
const socketConnect = net.Socket.prototype.connect;
lock(net.Socket.prototype, 'connect', function (...args) {
  // Node internally passes a normalized [options, callback] pair as one array.
  const values = Array.isArray(args[0]) ? args[0] : args;
  const first = values[0];
  if (first && typeof first === 'object') {
    if (first.path || first.socketPath || first.lookup || first.localAddress) fail('network');
    address(first.host || first.hostname, first.port);
  } else {
    if (typeof first !== 'number') fail('network');
    address(typeof values[1] === 'string' ? values[1] : undefined, first);
  }
  return socketConnect.apply(this, args);
});
const listen = net.Server.prototype.listen;
lock(net.Server.prototype, 'listen', function (...args) {
  const values = Array.isArray(args[0]) ? args[0] : args;
  const first = values[0];
  if (first && typeof first === 'object') {
    if (first.path || first.fd !== undefined || first.host !== '127.0.0.1' || Number(first.port) !== harnessPort) fail('listen');
  } else if (first !== harnessPort || values[1] !== '127.0.0.1') fail('listen');
  return listen.apply(this, args);
});

function target(value, options) {
  let url;
  try {
    if (typeof value === 'string' || value instanceof URL) url = new URL(value);
    else if (value && typeof value.url === 'string') url = new URL(value.url);
    else {
      const config = value || options || {};
      if (config.socketPath || config.lookup || config.agent || config.createConnection) fail('network');
      url = new URL((config.protocol || 'http:') + '//' + (config.hostname || config.host || '') +
                    ':' + config.port + (config.path || '/'));
    }
  } catch { fail('network'); }
  if (url.protocol !== 'http:' || url.username || url.password || url.hash || url.hostname !== '127.0.0.1') fail('network');
  address(url.hostname, url.port);
  return url;
}
function outbound(value, options = {}) {
  const url = target(value, options);
  const method = String(options.method || value?.method || 'GET').toUpperCase();
  if (Number(url.port) === gatewayPort) {
    if (!((method === 'POST' && url.pathname === '/v1/chat/completions') ||
          (method === 'GET' && ['/v1/models', '/api/version'].includes(url.pathname)))) fail('gateway_route');
  } else if (!route(method, url.pathname)) fail('harness_route');
  return url;
}
const nativeFetch = globalThis.fetch;
lock(globalThis, 'fetch', function (value, options = {}) {
  outbound(value, options);
  // Redirects can never turn a permitted loopback request into an outside one.
  return nativeFetch(value, {...options, redirect: 'error'});
});
for (const module of [http, https]) {
  for (const name of ['request', 'get']) {
    const original = module[name];
    lock(module, name, function (value, options, callback) {
      outbound(value, typeof options === 'object' ? options : {});
      return original.apply(this, arguments);
    });
  }
}
const ID = '[A-Za-z0-9_-]{1,200}';
const BOT = new RegExp('^/api/bots/' + ID + '$');
const TASK = new RegExp('^/api/bots/' + ID + '/tasks$');
const TASK_ONE = new RegExp('^/api/bots/' + ID + '/tasks/' + ID + '$');
const SEND = new RegExp('^/api/bots/' + ID + '/messages$');
const INTERRUPT = new RegExp('^/api/bots/' + ID + '/interrupt$');
const READ = new RegExp('^/api/threads/' + ID + '/(?:messages|job)$');
function route(method, path) {
  if (method === 'GET') return ['/api/health', '/api/bots', '/api/instances'].includes(path) || READ.test(path);
  if (method === 'POST') return path === '/api/bots' || TASK.test(path) || SEND.test(path) || INTERRUPT.test(path);
  return method === 'PATCH' && (BOT.test(path) || TASK_ONE.test(path));
}
function record(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
function keys(value, allowed) { return record(value) && Object.keys(value).every(key => allowed.includes(key)); }
function id(value) { return typeof value === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(value); }
function selection(value) {
  return keys(value, ['instanceId', 'model']) && value.instanceId === 'jarvisApi' && value.model === 'jarvis-development';
}
function bodyAllowed(path, method, body) {
  if (path === '/api/bots') {
    return keys(body, ['name', 'title', 'description', 'section', 'modelSelection', 'requireAvailableModel']) &&
      typeof body.name === 'string' && body.name.length > 0 && body.name.length <= 100 &&
      (body.modelSelection === undefined || selection(body.modelSelection));
  }
  if (SEND.test(path)) return keys(body, ['text', 'threadId', 'sendId']) && typeof body.text === 'string' &&
    body.text.length > 0 && body.text.length <= 100000 && id(body.threadId) &&
    typeof body.sendId === 'string' && /^[A-Za-z0-9_-]{16,80}$/.test(body.sendId);
  if (TASK.test(path)) return keys(body, ['title']) && (body.title === undefined ||
    (typeof body.title === 'string' && body.title.length <= 80));
  if (INTERRUPT.test(path)) return keys(body, ['threadId']) && id(body.threadId);
  return method === 'PATCH' && keys(body, ['modelSelection', 'requireAvailableModel']) && selection(body.modelSelection);
}
function refuse(res, status, reason) {
  res.writeHead(status, {'content-type': 'application/json', 'connection': 'close'});
  res.end(JSON.stringify({error: 'jarvis_openmaus_guard:' + reason}));
}
function authorized(header) {
  const expected = Buffer.from('Bearer ' + token);
  const provided = Buffer.from(typeof header === 'string' ? header : '');
  return provided.length === expected.length && crypto.timingSafeEqual(provided, expected);
}
const emit = http.Server.prototype.emit;
lock(http.Server.prototype, 'emit', function (event, req, res, ...rest) {
  if (event === 'upgrade' || event === 'connect') { req.socket?.destroy(); return false; }
  if (event !== 'request') return emit.call(this, event, req, res, ...rest);
  if (req.socket.localAddress !== '127.0.0.1' || req.socket.localPort !== harnessPort ||
      req.socket.remoteAddress !== '127.0.0.1' || !authorized(req.headers.authorization)) {
    refuse(res, 403, 'control_auth'); return true;
  }
  let url;
  try { url = new URL(req.url, 'http://127.0.0.1:' + harnessPort); } catch { refuse(res, 400, 'url'); return true; }
  const method = req.method || 'GET';
  if (url.origin !== 'http://127.0.0.1:' + harnessPort || !route(method, url.pathname)) {
    refuse(res, 403, 'route'); return true;
  }
  // A local capability protects the narrowed API. Upstream still independently
  // applies its normal loopback owner and bot/task validation.
  delete req.headers.authorization;
  if (method === 'GET') return emit.call(this, event, req, res, ...rest);
  const chunks = []; let size = 0; let rejected = false;
  req.on('data', chunk => {
    size += chunk.length;
    if (size > 131072 && !rejected) { rejected = true; refuse(res, 413, 'body_limit'); }
    if (!rejected) chunks.push(chunk);
  });
  req.on('error', () => { if (!rejected && !res.headersSent) refuse(res, 400, 'body'); rejected = true; });
  req.on('end', () => {
    if (rejected) return;
    const bytes = Buffer.concat(chunks); let body;
    try { body = JSON.parse(bytes.toString('utf8') || '{}'); } catch { refuse(res, 400, 'json'); return; }
    if (!bodyAllowed(url.pathname, method, body)) { refuse(res, 403, 'body_schema'); return; }
    // Replay checked bytes to the ordinary upstream readBody and schema checks.
    const replay = Readable.from([bytes]);
    for (const key of ['headers', 'rawHeaders', 'trailers', 'rawTrailers', 'method', 'url', 'httpVersion',
                       'httpVersionMajor', 'httpVersionMinor', 'socket', 'connection']) replay[key] = req[key];
    replay.aborted = false; replay.complete = true;
    replay.setTimeout = req.setTimeout.bind(req);
    emit.call(this, event, replay, res, ...rest);
  });
  return true;
});
syncBuiltinESMExports();
Object.freeze(module.exports = {route, bodyAllowed});
