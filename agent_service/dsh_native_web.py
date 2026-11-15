"""Native MCP's opt-in public GET transport; no browser or decision loop.

The DOM and URL capabilities are the established public-search implementation.
Only the already reviewed pinned-IP GET primitive is reused, without starting
its legacy browser session. HTTP redirects and ambient credentials never leave
this transport.
"""
import base64
from copy import deepcopy
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

from .browser_interaction import InteractionError
from .browser_javascript import JavascriptEdgeSession
from .browser_public import _DOM, validate_public_target
from .computer import write_new
from .public_site_profiles import PROFILES


MODE = 'public_search_navigation'
SITES = ('python_docs', 'python_org', 'pandas_docs', 'django_docs')
SECRET = re.compile(r'https?://|www\.|sk-[A-Za-z0-9]|(?:password|passwd|api.?key|secret|token|credential|验证码|密码|密钥)\s*[:=]', re.I)


def _fail(code):
    raise ValueError('native_web_' + code)


def validate_query(task, query):
    if (type(query) is not str or not query.strip() or query != query.strip()
            or len(query) > 120 or query not in task or SECRET.search(query)
            or any(ord(c) < 32 or ord(c) == 127 for c in query)):
        _fail('query_rejected')
    return query


def interaction_config(task, hosts, version=4):
    if type(version) is not int or version not in {1, 2, 3, 4}:
        _fail('policy_version_invalid')
    if type(task) is not str or not task.strip() or type(hosts) is not list or not hosts:
        _fail('scope_invalid')
    profiles = {site: deepcopy(PROFILES[site]) for site in SITES
                if urlsplit(PROFILES[site]['start']).hostname in hosts}
    if set(hosts) != {urlsplit(profile['start']).hostname for profile in profiles.values()}:
        _fail('host_unsupported')
    if version >= 2 and 'python_org' in profiles:
        # Native search results currently omit the canonical trailing slash.
        # This accepts only the same mature document path, with its canonical
        # slash checked again before any GET or redirect is forwarded.
        original = PROFILES['python_org']['target']
        prefix = original.removesuffix('[A-Za-z0-9_./-]+/')
        if prefix == original:
            _fail('profile_adapter_changed')
        profiles['python_org']['target'] = '(?:' + original + '|' + prefix + r'(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_-]+)'
    return {'schema': version, 'mode': MODE, 'task': task, 'profiles': profiles, 'dom': _DOM}


def native_public_target(policy, site, url):
    try:
        return validate_public_target({'site': site}, url)
    except (InteractionError, ValueError):
        if policy['schema'] not in {2, 3, 4} or site != 'python_org' or type(url) is not str or url.endswith('/'):
            _fail('target_rejected')
        if not re.fullmatch('[A-Za-z0-9_-]+', urlsplit(url).path.rsplit('/', 1)[-1]):
            _fail('target_rejected')
        try:
            return validate_public_target({'site': site}, url + '/')
        except (InteractionError, ValueError):
            _fail('target_rejected')


class NativeWebTransport:
    """A fresh per-task transport, journaled separately from native tool receipts."""

    def __init__(self, hosts, task, root, version=4):
        self.config = interaction_config(task, hosts, version=version)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        if list(self.root.iterdir()):
            _fail('fresh_transport_required')
        self.pins = {}
        self.calls = 0
        self.blocked = False
        self.lock = threading.Lock()
        write_new(self.root / 'policy.json', self.config)

    def bind_token(self, token):
        write_new(self.root / 'capability.json', {'schema': 1, 'token_sha256': sha256(token.encode()).hexdigest()})

    def _profile(self, url):
        if type(url) is not str or len(url) > 2048 or any(ord(c) <= 32 for c in url):
            _fail('url_rejected')
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None
                or parsed.port is not None or parsed.fragment or '\\' in url
                or parsed.netloc != parsed.hostname):
            _fail('url_rejected')
        for site, profile in self.config['profiles'].items():
            if parsed.hostname == urlsplit(profile['start']).hostname:
                return site, profile, parsed
        _fail('host_rejected')

    def _allowed(self, value):
        if (type(value) is not dict or set(value) != {'url', 'resource', 'navigation'}
                or type(value['navigation']) is not bool
                or value['resource'] not in {'document', 'script', 'stylesheet', 'font', 'image', 'fetch', 'xhr'}):
            _fail('request_rejected')
        site, profile, parsed = self._profile(value['url'])
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        if value['navigation'] and value['resource'] == 'document':
            if value['url'] == profile['start']:
                return parsed.hostname, True
            if parsed.path == profile['search']:
                query = dict(pairs).get('q')
                validate_query(self.config['task'], query)
                if len(pairs) != len(profile['fixed']) + 1 or dict(pairs) != {'q': query, **profile['fixed']}:
                    _fail('search_parameters_rejected')
                return parsed.hostname, True
            native_public_target(self.config, site, value['url'])
            return parsed.hostname, True
        if value['navigation'] or value['resource'] == 'document':
            _fail('frame_rejected')
        if [parsed.path, value['resource']] in [list(pair) for pair in profile['support']] and not parsed.query:
            return parsed.hostname, False
        static = profile['static']
        if static and re.fullmatch(static, parsed.path) and value['resource'] in {'script', 'stylesheet', 'font', 'image'}:
            if (not pairs or profile['asset_query'] == 'v' and len(pairs) == 1 and pairs[0][0] == 'v'
                    and re.fullmatch(r'[a-fA-F0-9]{1,64}', pairs[0][1])):
                return parsed.hostname, False
        _fail('asset_rejected')

    def dispatch(self, value):
        with self.lock:
            if self.blocked:
                _fail('transport_locked')
            self.calls += 1
            if self.calls > 160:
                self.blocked = True
                _fail('request_limit')
            folder = self.root / ('request-%04d' % self.calls)
            folder.mkdir()
            write_new(folder / 'intent.json', {'schema': 1, 'request': value, 'method': 'GET'})
        try:
            host, document = self._allowed(value)
            with self.lock:
                if host not in self.pins:
                    addresses = sorted({row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
                    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                        _fail('dns_rejected')
                    self.pins[host] = addresses[0]
                    write_new(self.root / ('pin-' + host + '.json'), {'host': host, 'address': addresses[0]})
                pinned = self.pins[host]
            primitive = SimpleNamespace(origin=('https', host, 443), pinned_address=pinned)
            status, headers, body = JavascriptEdgeSession._get(primitive, value['url'], {})
            content_type = next((v for k, v in headers.items() if k.lower() == 'content-type'), '')
            effective_url = value['url']
            redirect = None
            if document and status in {301, 308}:
                site, _, parsed = self._profile(value['url'])
                canonical = native_public_target(self.config, site, value['url'])
                location = next((v for k, v in headers.items() if k.lower() == 'location'), '')
                if (canonical != value['url'] + '/' or location not in {canonical, parsed.path + '/'}
                        or self.config['schema'] not in {2, 3, 4} or site != 'python_org'):
                    _fail('redirect_rejected')
                # Playwright routing does not intercept the next request in a
                # browser redirect chain. Resolve this one exact canonical GET
                # here over the same pin/SNI, and never forward Location.
                redirect = {'status': status, 'from': value['url'], 'to': canonical}
                write_new(folder / 'redirect.json', {**redirect, 'location': location,
                    'body_sha256': sha256(body).hexdigest(), 'bytes': len(body)})
                status, headers, body = JavascriptEdgeSession._get(primitive, canonical, {})
                content_type = next((v for k, v in headers.items() if k.lower() == 'content-type'), '')
                effective_url = canonical
            if (status != 200 or 'attachment' in next((v for k, v in headers.items() if k.lower() == 'content-disposition'), '').lower()
                    or document and content_type.split(';')[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}):
                _fail('response_rejected')
            safe_headers = {'content-type': content_type}
            if document:
                safe_headers['content-security-policy'] = "worker-src 'none'; frame-src 'none'; object-src 'none'"
            result = {'ok': True, 'status': status, 'headers': safe_headers,
                      'body': base64.b64encode(body).decode('ascii'), 'effective_url': effective_url, 'request_id': folder.name}
            write_new(folder / 'result.json', {'ok': True, 'status': status,
                'body_sha256': sha256(body).hexdigest(), 'bytes': len(body), 'content_type': content_type,
                'effective_url': effective_url, 'request_id': folder.name, **({'redirect': redirect} if redirect else {})})
            return result
        except Exception as error:
            # The parent/native guard decides whether this was a blocked
            # background asset or an UNKNOWN navigation/action. Never retry GET.
            write_new(folder / 'result.json', {'ok': False, 'code': str(error) if isinstance(error, ValueError) else 'native_web_transport_failed'})
            return {'ok': False, 'code': str(error) if isinstance(error, ValueError) else 'native_web_transport_failed'}


def inspect_web(root, expected_config=None):
    """Pure historical proof check. Never resolves DNS, fetches or opens UI."""
    root = Path(root)
    read = lambda path: json.loads(path.read_text('utf-8-sig'))
    config = read(root / 'profile-input.json')
    policy = config.get('browserInteraction')
    if policy is None:
        if (root / 'web').exists():
            _fail('unexpected_transport_proof')
        return {'enabled': False, 'actions': 0, 'requests': 0, 'trusted_call_ids': [], 'action_call_ids': []}
    if policy != interaction_config(policy.get('task'), config.get('allowedBrowserHosts'), version=policy.get('schema')):
        _fail('policy_changed')
    if expected_config is not None and policy != expected_config:
        _fail('policy_changed')
    if (config.get('readOnlyContinuation') is not False or config.get('officeTools')
            or config.get('windowsTools') or read(root / 'web/policy.json') != policy):
        _fail('scope_changed')
    capability = read(root / 'web/capability.json')
    if set(capability) != {'schema', 'token_sha256'} or capability['schema'] != 1 or not re.fullmatch('[a-f0-9]{64}', capability['token_sha256']):
        _fail('capability_changed')
    transport = NativeWebTransport.__new__(NativeWebTransport)
    transport.config = policy
    requests = []
    request_map = {}
    for folder in sorted((root / 'web').glob('request-*')):
        intent, result = read(folder / 'intent.json'), read(folder / 'result.json')
        if set(intent) != {'schema', 'request', 'method'} or intent['schema'] != 1 or intent['method'] != 'GET':
            _fail('request_proof_changed')
        if result.get('ok') is True:
            transport._allowed(intent['request'])
            if (result.get('status') != 200 or type(result.get('bytes')) is not int
                    or not 0 <= result['bytes'] <= 2 * 1024 * 1024
                    or not re.fullmatch('[a-f0-9]{64}', result.get('body_sha256', ''))):
                _fail('response_proof_changed')
            if policy['schema'] >= 2 and result.get('request_id') != folder.name:
                _fail('request_identity_changed')
            effective = result.get('effective_url', intent['request']['url'] if policy['schema'] == 1 else None)
            if result.get('redirect'):
                site, _, _ = transport._profile(intent['request']['url'])
                canonical = native_public_target(policy, site, intent['request']['url'])
                redirect = read(folder / 'redirect.json')
                if (policy['schema'] < 2 or site != 'python_org' or not intent['request']['navigation']
                        or canonical != intent['request']['url'] + '/' or effective != canonical
                        or result['redirect'] != {k: redirect.get(k) for k in ('status', 'from', 'to')}
                        or redirect.get('status') not in {301, 308} or redirect.get('from') != intent['request']['url']
                        or redirect.get('to') != canonical or redirect.get('location') not in {canonical, urlsplit(canonical).path}
                        or type(redirect.get('bytes')) is not int or not 0 <= redirect['bytes'] <= 2 * 1024 * 1024
                        or not re.fullmatch('[a-f0-9]{64}', redirect.get('body_sha256', ''))):
                    _fail('redirect_proof_changed')
            elif effective != intent['request']['url'] or (folder / 'redirect.json').exists():
                _fail('content_url_proof_changed')
        elif result.get('ok') is not False or type(result.get('code')) is not str:
            _fail('response_proof_changed')
        requests.append((intent, result))
        request_map[folder.name] = (intent, result)
    pins = {}
    for pin_path in (root / 'web').glob('pin-*.json'):
        pin = read(pin_path)
        if (set(pin) != {'host', 'address'} or pin['host'] not in config['allowedBrowserHosts']
                or pin_path.name != 'pin-' + pin['host'] + '.json'
                or not ipaddress.ip_address(pin['address']).is_global):
            _fail('pin_proof_changed')
        pins[pin['host']] = pin
    if any(urlsplit(intent['request']['url']).hostname not in pins for intent, result in requests if result['ok']):
        _fail('pin_proof_missing')
    actions, probes, snapshots, installs = [], [], {}, 0
    native_intents, native_results = {}, {}
    probe_values = {}
    health_values = {}
    final_ids = []
    for file in (root / 'tools').glob('*.web-*.json'):
        receipt = read(file)
        phase = receipt.get('phase')
        if (phase not in {'model', 'final'} or receipt.get('schema') != 1
                or not receipt.get('call_id', '').startswith('jarvis-web-' + phase + '-')
                or receipt.get('result', {}).get('operation') != ('final' if phase == 'final' else 'health')
                or receipt['result'].get('ok') is not True):
            _fail('health_proof_changed')
        health_values[receipt['call_id']] = receipt['result']
        if phase == 'final':
            final_ids.append(receipt['call_id'])
    source = (Path(__file__).resolve().parents[1] / 'integrations/dsh-native/browser-interaction.mjs').read_bytes().decode('utf-8')
    fixed = 'async function fixedProbe' + source.split('async function fixedProbe', 1)[1].split('\n\nexport function probeCode', 1)[0].rstrip()
    prefix = 'async page => (' + fixed + ')(page, '
    for file in (root / 'tools').glob('*.intent.json'):
        intent, result = read(file), read(file.with_name(file.name.replace('.intent.json', '.result.json')))
        native_intents[intent['call_id']] = intent
        native_results[intent['call_id']] = result
        name = intent.get('name', '').removeprefix('mcp__playwright-mcp__')
        if name == 'browser_run_code_unsafe':
            final = read(file.with_name(file.name.replace('.intent.json', '.final.json')))
            if (not intent.get('call_id', '').startswith('jarvis-web-probe-') or result.get('unknown') is not False
                    or final.get('unknown') is not False or result.get('result') != final.get('result')):
                _fail('probe_proof_changed')
            arguments = intent.get('arguments')
            if type(arguments) is not dict or set(arguments) != {'code'} or type(arguments['code']) is not str:
                _fail('probe_source_changed')
            code = arguments['code']
            if not code.startswith(prefix) or not code.endswith(')'):
                _fail('probe_source_changed')
            payload = json.loads(code[len(prefix):-1])
            operation = payload.get('operation')
            required = {'operation', 'policy', 'policy_sha256', 'gateway', 'parent_call_id'}
            if operation == 'install':
                required.add('local_token')
            required |= {'refs'} if operation == 'snapshot' else {'action', 'args'} if operation == 'prepare' else {'action'} if operation == 'verify' else set()
            if (set(payload) != required or operation not in {'install', 'snapshot', 'prepare', 'verify', 'health', 'final'}
                    or payload['policy'] != policy or payload['gateway'] != config['gatewayUrl']
                    or payload['policy_sha256'] != sha256(json.dumps(policy, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
                    or type(payload['parent_call_id']) is not str
                    or not intent['call_id'].startswith('jarvis-web-probe-' + operation + '-')):
                _fail('probe_source_changed')
            if operation == 'install' and (type(payload['local_token']) is not str or len(payload['local_token']) < 16
                    or sha256(payload['local_token'].encode()).hexdigest() != capability['token_sha256']):
                _fail('capability_changed')
            if operation == 'snapshot' and (type(payload['refs']) is not list or len(payload['refs']) > 512
                    or any(type(ref) is not str or not re.fullmatch('(f[0-9]+)?e[0-9]+', ref) for ref in payload['refs'])
                    or len(set(payload['refs'])) != len(payload['refs'])):
                _fail('probe_source_changed')
            raw = result['result']
            text = '\n'.join(part['text'] for part in raw.get('value', {}).get('content', raw.get('content', []))
                             if part.get('type') == 'text' and type(part.get('text')) is str)
            match = re.search(r'(?:^|\n)### Result\n([\s\S]*?)(?:\n### |$)', text)
            if not match:
                _fail('probe_result_missing')
            proof = json.loads(match[1].strip())
            if proof.get('ok') is not True or proof.get('operation') != operation:
                _fail('probe_result_changed')
            probe_values.setdefault(payload['parent_call_id'], []).append((payload, proof))
            probes.append(intent)
            installs += intent['call_id'].startswith('jarvis-web-probe-install-')
        if name == 'browser_snapshot' and result.get('web_verification'):
            value = result['web_verification']
            if value.get('operation') != 'snapshot' or value.get('snapshot_call_id') != intent.get('call_id'):
                _fail('snapshot_proof_changed')
            snapshots[intent['call_id']] = value
        elif name.startswith('browser_') and result.get('web_verification', {}).get('operation') == 'health':
            health_values[intent['call_id']] = result['web_verification']
        if name in {'browser_type', 'browser_click'}:
            before, after = result.get('web_before'), result.get('web_verification')
            if (result.get('unknown') is not False or not before or not after
                    or before.get('ok') is not True or after.get('ok') is not True
                    or before.get('action') != name or after.get('action') != name
                    or before.get('args') != intent.get('arguments')):
                _fail('action_proof_changed')
            if name == 'browser_type':
                validate_query(policy['task'], intent['arguments']['text'])
            actions.append(intent)
    if installs != 1 or not probes or len(final_ids) != 1:
        _fail('install_proof_missing')
    used = set()
    used_navigation_requests = set()
    for action in actions:
        result = native_results[action['call_id']]
        before, after = result['web_before'], result['web_verification']
        source_id = before.get('snapshot_call_id')
        snapshot = snapshots.get(source_id)
        if (not snapshot or source_id in used or not 0 <= action['at'] - native_results[source_id]['at'] <= 45000
                or not any(control.get('ref') == action['arguments'].get('target')
                and control.get('identity') == before.get('identity') for control in snapshot.get('controls', []))):
            _fail('action_snapshot_changed')
        used.add(source_id)
        linked = probe_values.get(action['call_id'], [])
        prepares = [(p, v) for p, v in linked if p['operation'] == 'prepare']
        verifies = [(p, v) for p, v in linked if p['operation'] == 'verify']
        if (len(prepares) != 2 or len(verifies) != 1 or len(linked) != 3
                or any(p['args'] != action['arguments'] or p['action'] != before['action'] for p, _ in prepares)
                or verifies[0][0]['action'] != before['action'] or verifies[0][1] != after
                or not any(v == {k: val for k, val in before.items() if k != 'snapshot_call_id'} for _, v in prepares)):
            _fail('action_probe_binding_changed')
        if (before.get('kind') not in {'input', 'submit', 'target'} or after.get('kind') != before['kind']
                or type(before.get('before_requests')) is not int or type(after.get('requests')) is not int):
            _fail('action_verification_changed')
        if before['action'] == 'browser_type' and not action['arguments'].get('submit'):
            if (before['kind'] != 'input' or after.get('query') != action['arguments']['text']
                    or before.get('url') != after.get('url')):
                _fail('fill_verification_changed')
        else:
            validate_query(policy['task'], after.get('query'))
            after_url = after.get('url', '').split('#')[0]
            content_url = after.get('content_url', after_url if policy['schema'] == 1 else None)
            transport._allowed({'url': after_url, 'resource': 'document', 'navigation': True})
            if (after['requests'] <= before['before_requests']
                    or before['kind'] == 'target' and (after_url != before.get('target_url')
                        or content_url != before.get('canonical_target', before.get('target_url')))
                    or not any(record['request']['url'] == after_url and response['ok'] is True and response['status'] == 200
                        and response.get('effective_url', record['request']['url'] if policy['schema'] == 1 else None) == content_url for record, response in requests)):
                _fail('navigation_transport_proof_missing')
            if policy['schema'] >= 2:
                request_id = after.get('document_request_id')
                selected = request_map.get(request_id)
                if (request_id in used_navigation_requests or selected is None or selected[0]['request']['url'] != after_url
                        or selected[0]['request']['navigation'] is not True or selected[1]['ok'] is not True
                        or selected[1]['status'] != 200 or selected[1]['effective_url'] != content_url):
                    _fail('navigation_request_binding_changed')
                used_navigation_requests.add(request_id)
    for source_id, snapshot in snapshots.items():
        linked = probe_values.get(source_id, [])
        if (len(linked) != 1 or linked[0][0]['operation'] != 'snapshot'
                or linked[0][1] != {k: v for k, v in snapshot.items() if k != 'snapshot_call_id'}):
            _fail('snapshot_probe_binding_changed')
        raw = native_results[source_id]['result']
        text = '\n'.join(part['text'] for part in raw.get('value', {}).get('content', raw.get('content', []))
                         if part.get('type') == 'text' and type(part.get('text')) is str)
        refs = list(dict.fromkeys(re.findall(r'\[ref=((?:f[0-9]+)?e[0-9]+)\]', text)))
        if linked[0][0]['refs'] != refs or any(control.get('ref') not in refs for control in snapshot.get('controls', [])):
            _fail('snapshot_native_refs_changed')
    for parent, values in probe_values.items():
        if parent in snapshots or any(action['call_id'] == parent for action in actions):
            continue
        if parent in health_values:
            if len(values) != 1 or values[0][1] != health_values[parent]:
                _fail('health_probe_binding_changed')
            continue
        if (len(values) != 1 or values[0][0]['operation'] != 'install'
                or native_intents.get(parent, {}).get('name') != 'mcp__playwright-mcp__browser_navigate'
                or native_intents[parent].get('arguments') != {'url': 'about:blank'}):
            _fail('orphan_probe_proof')
    successful = sum(result['ok'] for _, result in requests)
    final = health_values[final_ids[0]]
    final_url = final.get('url', '').split('#')[0]
    final_content = final.get('content_url', final_url if policy['schema'] == 1 else None)
    if (final_url != 'about:blank' and not any(intent['request']['navigation'] and intent['request']['url'] == final_url
            and result['ok'] and result['status'] == 200
            and result.get('effective_url', intent['request']['url'] if policy['schema'] == 1 else None) == final_content for intent, result in requests)):
        _fail('final_document_proof_missing')
    if policy['schema'] >= 2 and final_url != 'about:blank':
        selected = request_map.get(final.get('document_request_id'))
        if (selected is None or selected[0]['request']['url'] != final_url or selected[0]['request']['navigation'] is not True
                or selected[1]['ok'] is not True or selected[1]['status'] != 200 or selected[1]['effective_url'] != final_content):
            _fail('final_request_binding_changed')
    observed_counts = [value.get('requests') for value in [*health_values.values(), *snapshots.values(),
        *(native_results[action['call_id']]['web_verification'] for action in actions)] if 'requests' in value]
    if (health_values[final_ids[0]].get('finished') is not True
            or any(type(value.get('requests')) is not int or not 0 <= value['requests'] <= successful for value in health_values.values())
            or any(type(count) is not int or not 0 <= count <= final['requests'] for count in observed_counts)
            or any(parent not in probe_values for parent in health_values)):
        _fail('final_health_proof_changed')
    return {'enabled': True, 'actions': len(actions), 'snapshots': len(snapshots),
            'probes': len(probes), 'requests': len(requests), 'successful_requests': successful,
            'successful_http_gets': sum(1 + bool(result.get('redirect')) for _, result in requests if result['ok']),
            'trusted_call_ids': [intent['call_id'] for intent in probes], 'action_call_ids': [intent['call_id'] for intent in actions]}
