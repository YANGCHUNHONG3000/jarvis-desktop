import json
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_web as web
from agent_service.browser_public import _DOM
from agent_service.public_site_profiles import PROFILES


TASK = 'Use the official Python site to search for getting started and save a summary.'
HOSTS = ['www.python.org']
LOCAL_DNS = web.socket.getaddrinfo


def request(url='https://www.python.org/search/?q=getting+started&submit=', resource='document', navigation=True):
    return dict(url=url, resource=resource, navigation=navigation)


@pytest.fixture
def transport(tmp_path, monkeypatch):
    value = web.NativeWebTransport(HOSTS, TASK, tmp_path / 'web')
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda *_a, **_k: [(2, 1, 6, '', ('93.184.215.14', 443))])
    return value


def test_configuration_reuses_reviewed_dom_and_profiles_and_does_not_start_browser():
    value = web.interaction_config(TASK, HOSTS, version=1)
    assert value['dom'] == _DOM
    assert value['profiles'] == {'python_org': PROFILES['python_org']}
    assert value['task'] == TASK
    current = web.interaction_config(TASK, HOSTS, version=2)
    assert current['schema'] == 2
    assert web.re.fullmatch(current['profiles']['python_org']['target'], '/about/gettingstarted')
    assert not web.re.fullmatch(current['profiles']['python_org']['target'], '/downloads/file.exe')
    assert value['profiles']['python_org']['target'] == PROFILES['python_org']['target']
    rebuilt_legacy = web.interaction_config(TASK, HOSTS, version=1)
    assert rebuilt_legacy == value
    latest = web.interaction_config(TASK, HOSTS, version=3)
    assert latest['schema'] == 3 and latest['profiles'] == current['profiles'] and latest['dom'] == current['dom']
    newest = web.interaction_config(TASK, HOSTS)
    assert newest['schema'] == 4 and newest['profiles'] == latest['profiles'] and newest['dom'] == latest['dom']


@pytest.mark.parametrize('query', ['different task content', 'https://www.python.org', '', ' started ', 'password=foo', 'sk-project-secret', 'getting\nstarted'])
def test_query_must_be_literal_task_substring_without_credentials(query):
    task = TASK if query == 'different task content' else TASK + ' ' + query
    with pytest.raises(ValueError, match='query_rejected'):
        web.validate_query(task, query)


@pytest.mark.parametrize('hosts', [[], ['example.com'], ['www.python.org', 'example.com'], ['www.ikea.com']])
def test_only_mature_noncommerce_profiles_are_interactive(hosts):
    with pytest.raises(ValueError):
        web.interaction_config(TASK, hosts)


@pytest.mark.parametrize('value', [
    request('https://www.python.org/accounts/logout/'),
    request('https://www.python.org/search/?q=private+workspace&submit='),
    request('https://www.python.org/search/?q=getting+started&submit=&extra=yes'),
    request('https://www.python.org/search/?q=getting+started&q=getting+started&submit='),
    request('https://www.python.org/search/?q=getting+started'),
    request('http://www.python.org/'), request('https://www.python.org:443/'),
    request('https://other.org/'), request('https://user:pass@www.python.org/'),
    request('https://www.python.org/downloads/file.exe'),
    request('https://www.python.org/static/app.js', navigation=False, resource='document'),
    request('https://www.python.org/', navigation=False),
    request('https://www.python.org/static/app.js?token=secret', navigation=False, resource='script'),
    dict(request(), method='POST'),
])
def test_transport_rejects_effectful_or_unbound_paths_before_any_network(transport, monkeypatch, value):
    calls = []
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: calls.append('network'))
    assert transport.dispatch(value)['ok'] is False
    assert not calls


def test_transport_pins_public_dns_and_reuses_credentialless_bounded_get(transport, monkeypatch):
    observed = []
    def get(receiver, url, headers):
        observed.append((receiver.origin, receiver.pinned_address, url, headers))
        return 200, {'Content-Type': 'text/html; charset=utf-8', 'Set-Cookie': 'never-forward', 'Location': 'never-follow'}, b'<html>search</html>'
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', get)
    result = transport.dispatch(request())
    assert result['ok'] is True
    assert result['headers'] == {'content-type': 'text/html; charset=utf-8',
        'content-security-policy': "worker-src 'none'; frame-src 'none'; object-src 'none'"}
    assert observed == [(('https', HOSTS[0], 443), '93.184.215.14', request()['url'], {})]
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda *_a, **_k: pytest.fail('DNS must remain pinned'))
    assert transport.dispatch(request())['ok'] is True
    result_record = json.loads((transport.root / 'request-0001/result.json').read_text())
    assert result_record['bytes'] == len(b'<html>search</html>')
    assert 'never-forward' not in json.dumps(result)


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', 'fc00::1'])
def test_private_dns_is_rejected_without_get(transport, monkeypatch, address):
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda *_a, **_k: [(2, 1, 6, '', (address, 443))])
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: pytest.fail('must not fetch private address'))
    assert transport.dispatch(request())['ok'] is False


@pytest.mark.parametrize('status,headers', [
    (301, {'content-type': 'text/html', 'location': 'https://www.python.org/'}),
    (401, {'content-type': 'text/html'}), (403, {'content-type': 'text/html'}),
    (200, {'content-type': 'application/octet-stream'}),
    (200, {'content-type': 'text/html', 'Content-Disposition': 'attachment; filename=download.html'}),
])
def test_redirect_auth_download_and_nonhtml_document_are_never_forwarded(transport, monkeypatch, status, headers):
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (status, headers, b'body'))
    assert transport.dispatch(request())['ok'] is False


def test_only_exact_profile_assets_are_supported(transport, monkeypatch):
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (200, {'content-type': 'application/javascript'}, b'/* fixed public asset */'))
    assert transport.dispatch(request('https://www.python.org/static/js/app.js', 'script', False))['ok'] is True
    assert transport.dispatch(request('https://www.python.org/account/app.js', 'script', False))['ok'] is False


@pytest.mark.parametrize('status', [301, 308])
@pytest.mark.parametrize('location', ['/about/gettingstarted/', 'https://www.python.org/about/gettingstarted/'])
def test_v2_pins_exactly_two_gets_and_never_forwards_browser_redirect(transport, monkeypatch, status, location):
    calls = []
    raw = 'https://www.python.org/about/gettingstarted'
    def get(_receiver, url, _headers):
        calls.append(url)
        if url == raw:
            return status, {'location': location, 'content-type': 'text/html'}, b'redirect body'
        return 200, {'content-type': 'text/html'}, b'<html>canonical content</html>'
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', get)
    value = transport.dispatch(request(raw))
    assert value['ok'] is True and value['status'] == 200
    assert 'location' not in value['headers'] and value['effective_url'] == raw + '/'
    assert calls == [raw, raw + '/']
    recorded = json.loads((transport.root / 'request-0001/result.json').read_text())
    assert recorded['redirect'] == {'status': status, 'from': raw, 'to': raw + '/'}
    assert recorded['status'] == 200 and recorded['effective_url'] == raw + '/'
    redirect = json.loads((transport.root / 'request-0001/redirect.json').read_text())
    assert redirect['status'] == status and redirect['to'] == raw + '/'


@pytest.mark.parametrize('status,location', [(302, '/about/gettingstarted/'), (307, '/about/gettingstarted/'),
    (301, 'https://other.org/about/gettingstarted/'), (301, '/about/help/'),
    (308, '/about/gettingstarted/?q=extra'), (301, '/about/gettingstarted//#fragment')])
def test_redirect_never_authorizes_another_host_path_query_fragment_or_status(transport, monkeypatch, status, location):
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (status, {'location': location}, b''))
    assert transport.dispatch(request('https://www.python.org/about/gettingstarted'))['ok'] is False


def test_v1_missing_slash_and_canonical_redirect_chain_stay_rejected(transport, tmp_path, monkeypatch):
    legacy = web.NativeWebTransport(HOSTS, TASK, tmp_path / 'v1', version=1)
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (301, {'location': '/about/gettingstarted/'}, b''))
    assert legacy.dispatch(request('https://www.python.org/about/gettingstarted'))['ok'] is False
    assert transport.dispatch(request('https://www.python.org/about/gettingstarted/'))['ok'] is False


def test_transport_directory_and_journal_are_never_replayed(transport):
    with pytest.raises(ValueError, match='fresh_transport_required'):
        web.NativeWebTransport(HOSTS, TASK, transport.root)


def test_parallel_assets_have_unique_journal_ids_and_one_public_dns_pin(transport, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    resolutions = []
    def resolve(*_a, **_k):
        resolutions.append(True)
        return [(2, 1, 6, '', ('93.184.215.14', 443))]
    monkeypatch.setattr(web.socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (200, {'content-type': 'application/javascript'}, b'/* public */'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(transport.dispatch, [request('https://www.python.org/static/js/app.js', 'script', False)] * 24))
    assert all(result['ok'] for result in results)
    assert len(list(transport.root.glob('request-*/result.json'))) == 24
    assert len(resolutions) == 1


def test_legacy_inspector_remains_readonly_and_cannot_adopt_transport(tmp_path, monkeypatch):
    (tmp_path / 'profile-input.json').write_text('{}')
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda *_a, **_k: pytest.fail('history cannot discover DNS'))
    assert web.inspect_web(tmp_path)['trusted_call_ids'] == []
    (tmp_path / 'web').mkdir()
    with pytest.raises(ValueError, match='unexpected_transport_proof'):
        web.inspect_web(tmp_path)


def test_short_lived_web_token_cannot_invoke_model_or_block_endpoint(transport, tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from agent_service.dsh_native_gateway import NativeGateway, serve
    monkeypatch.setattr(web.socket, 'getaddrinfo', lambda host, *args, **kwargs: LOCAL_DNS(host, *args, **kwargs)
        if host == '127.0.0.1' else [(2, 1, 6, '', ('93.184.215.14', 443))])
    monkeypatch.setattr(web.JavascriptEdgeSession, '_get', lambda *_a: (200, {'content-type': 'text/html'}, b'<html>public</html>'))
    def never_model():
        pytest.fail('web capability must not invoke any model')
    gateway = NativeGateway(tmp_path / 'gateway', web=transport, client_factory=never_model)
    with serve(gateway) as url:
        def post(path, token, value):
            return urlopen(Request(url + path, data=json.dumps(value).encode(),
                headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}), timeout=3)
        for path, token in [('/v1/chat/completions', gateway.web_token), ('/jarvis/block', gateway.web_token), ('/jarvis/web', gateway.token)]:
            with pytest.raises(HTTPError) as error:
                post(path, token, request())
            assert error.value.code == 403
        with post('/jarvis/web', gateway.web_token, request()) as response:
            assert json.load(response)['ok'] is True
        assert gateway.calls == 0 and gateway.blocked is False
    with pytest.raises(OSError):
        urlopen(Request(url + '/jarvis/web', data=b'{}', headers={'Authorization': 'Bearer ' + gateway.web_token}), timeout=1)
