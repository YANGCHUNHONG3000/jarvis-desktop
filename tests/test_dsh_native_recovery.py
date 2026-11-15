"""Offline preflight retry and immutable recovery proofs; real isolated ledger."""
from hashlib import sha256
import json

import pytest
import requests

from agent_service.dsh_native_gateway import NativeGateway, PREFLIGHT_FAILURE
from agent_service.dsh_native_recovery import inspect_recovery_source, validate_projection
from agent_service.dsh_native_input import JSON_SHAPES_VERSION, VERSION, project_request
from agent_service.model import ModelError
from test_dsh_native_gateway import body, Client, snapshot_body
from test_native_chat_model import completion
from test_openai_model import FakeSession, setup_client


def inventory(root):
    return {str(p.relative_to(root)): (sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob('*') if p.is_file()}


@pytest.mark.parametrize('network_error', [True, False])
def test_external_stop_during_preflight_prevents_retry_and_paid_post(setup_client, tmp_path, network_error):
    make, ledger, _ = setup_client
    gateway = None
    def stop(url):
        gateway.block('supervisor_timeout_no_replay')
        if network_error:
            raise requests.Timeout('offline-after-stop')
    session = FakeSession(result=completion(), on_get=stop)
    client = make(session)
    gateway = NativeGateway(tmp_path / 'gateway', client_factory=lambda: client)
    with pytest.raises(ValueError, match='model_call_stopped'):
        gateway.complete(body())
    assert not session.posts and client.calls == 0
    assert len(list((tmp_path / 'gateway').glob('call-*/attempt-*'))) == 1
    assert ledger.snapshot()['held_micro'] == ledger.snapshot()['charged_micro'] == 0


@pytest.mark.parametrize('get_index', [1, 2, 3])
def test_network_preflight_retry_settles_exactly_one_paid_request(setup_client, tmp_path, get_index):
    make, ledger, _ = setup_client
    session = FakeSession(result=completion())
    def fail_once(url):
        if len(session.gets) == get_index:
            raise requests.Timeout('offline')
    session.on_get = fail_once
    client = make(session)
    root = tmp_path / 'gateway'
    gateway = NativeGateway(root, client_factory=lambda: client)
    assert gateway.complete(body()) == completion()
    assert len(session.posts) == client.calls == 1
    assert ledger.snapshot()['held_micro'] == 0
    assert client.last_failure is None
    failure = json.loads(next(root.glob('call-*/attempt-01/failed.json')).read_text())
    assert failure['preflight_proof'] == PREFLIGHT_FAILURE and failure['automatic_retry'] is True
    before = inventory(root)
    assert NativeGateway(root, client_factory=lambda: client).complete(body()) == completion()
    assert inventory(root) == before and len(session.posts) == 1


def test_exhaustion_can_be_inspected_but_never_reopens_source(setup_client, tmp_path):
    make, ledger, _ = setup_client
    def fail(url):
        raise requests.Timeout('offline')
    session = FakeSession(on_get=fail)
    client = make(session)
    root = tmp_path / 'gateway'
    with pytest.raises(ValueError, match='model_call_stopped'):
        NativeGateway(root, client_factory=lambda: client).complete(body())
    assert len(session.gets) == 3 and not session.posts
    assert ledger.snapshot()['held_micro'] == ledger.snapshot()['charged_micro'] == 0
    before = inventory(root)
    proof = inspect_recovery_source(root)
    assert proof['request'] == body() and proof['completed_calls'] == 0
    assert proof['production'] is False
    with pytest.raises(ValueError, match='unknown_no_replay'):
        NativeGateway(root, client_factory=lambda: client).complete(body())
    assert inventory(root) == before


def test_paid_post_timeout_keeps_real_hold_and_has_no_preflight_proof(setup_client, tmp_path):
    make, ledger, _ = setup_client
    session = FakeSession(result=completion())
    def fail_post(url, **kwargs):
        session.posts.append((url, kwargs))
        raise requests.Timeout('offline paid outcome unknown')
    session.post = fail_post
    client = make(session)
    root = tmp_path / 'gateway'
    with pytest.raises(ValueError):
        NativeGateway(root, client_factory=lambda: client).complete(body())
    assert len(session.posts) == client.calls == 1
    assert client.last_failure is None and client.last_call['state'] == 'pending'
    snapshot = ledger.snapshot()
    assert snapshot['held_micro'] > 0 and snapshot['charged_micro'] == 0
    with pytest.raises(ValueError):
        inspect_recovery_source(root)
    assert ledger.snapshot() == snapshot


@pytest.mark.parametrize('mode', ['generic', 'pending', 'settled', 'missing_proof', 'reserve_failure'])
def test_no_retry_for_ambiguous_or_paid_failure(setup_client, tmp_path, mode):
    make, ledger, _ = setup_client
    if mode == 'reserve_failure':
        session = FakeSession(result=completion())
        def reserve(*args):
            raise requests.Timeout('ambiguous ledger failure')
        ledger.reserve = reserve
        client = make(session)
    else:
        class Broken(Client):
            last_call = None if mode in ('generic', 'missing_proof') else {'state': mode}
            last_failure = None if mode == 'missing_proof' else PREFLIGHT_FAILURE
            def complete_chat(self, *args, **kwargs):
                self.count += 1
                if mode == 'generic':
                    raise RuntimeError('model_network_failed')
                raise ModelError('model_network_failed')
        client = Broken()
    root = tmp_path / 'gateway'
    with pytest.raises(ValueError):
        NativeGateway(root, client_factory=lambda: client).complete(body())
    assert len(list(root.glob('call-*/attempt-*'))) == 1
    if mode == 'reserve_failure':
        assert client.last_failure is None and len(session.gets) == 3 and not session.posts
    else:
        assert client.count == 1
    with pytest.raises(ValueError, match='source_not_proven'):
        inspect_recovery_source(root)


@pytest.mark.parametrize('damage', ['request', 'proof', 'attempt', 'legacy', 'wire', 'projection'])
def test_recovery_rejects_incomplete_changed_or_legacy_proof(tmp_path, damage):
    class Offline(Client):
        last_call, last_failure = None, PREFLIGHT_FAILURE
        def complete_chat(self, *args, **kwargs):
            raise ModelError('model_network_failed')
    with pytest.raises(ValueError):
        NativeGateway(tmp_path, client_factory=Offline).complete(body())
    folder = next(tmp_path.glob('call-*'))
    if damage == 'request':
        (folder / 'request.json').write_text('{}')
    elif damage in ('wire', 'projection'):
        (folder / ('wire-request.json' if damage == 'wire' else 'projection.json')).write_text('{}')
    elif damage == 'proof':
        failed = folder / 'attempt-02/failed.json'
        value = json.loads(failed.read_text())
        value['preflight_proof']['reservation_started'] = True
        failed.write_text(json.dumps(value))
    elif damage == 'attempt':
        (folder / 'attempt-02/failed.json').rename(folder / 'attempt-02/interrupted.json')
    else:
        path = tmp_path / 'transport.json'
        value = json.loads(path.read_text())
        value['schema'] = 1
        path.write_text(json.dumps(value))
    before = inventory(tmp_path)
    with pytest.raises(ValueError, match='source_not_proven'):
        inspect_recovery_source(tmp_path)
    assert inventory(tmp_path) == before


def failed_shapes_gateway(root, monkeypatch):
    monkeypatch.setattr('agent_service.dsh_native_gateway.time.sleep', lambda _: None)
    class Offline(Client):
        last_call, last_failure = None, PREFLIGHT_FAILURE
        def complete_chat(self, *args, **kwargs):
            raise ModelError('model_network_failed')
    request = snapshot_body()
    with pytest.raises(ValueError, match='model_call_stopped'):
        NativeGateway(root, client_factory=Offline, input_policy=JSON_SHAPES_VERSION).complete(request)
    return request


def test_recovery_uses_explicit_transport_policy_and_preserves_raw_source(tmp_path, monkeypatch):
    request = failed_shapes_gateway(tmp_path, monkeypatch)
    before = inventory(tmp_path)
    proof = inspect_recovery_source(tmp_path)
    assert proof['request'] == request and proof['completed_calls'] == 0
    folder = next(tmp_path.glob('call-*'))
    intent = json.loads((folder / 'intent.json').read_bytes())
    validate_projection(folder, intent, request, policy=JSON_SHAPES_VERSION)
    with pytest.raises(ValueError, match='projection_changed'):
        validate_projection(folder, intent, request)
    assert inventory(tmp_path) == before


@pytest.mark.parametrize('damage', ['missing_policy', 'old_policy', 'unknown', 'none', 'boolean',
    'list', 'self_consistent_old_projection'])
def test_recovery_never_trusts_projection_self_declared_policy(tmp_path, monkeypatch, damage):
    request = failed_shapes_gateway(tmp_path, monkeypatch)
    path = tmp_path / 'transport.json'
    configuration = json.loads(path.read_bytes())
    if damage == 'missing_policy':
        del configuration['input_policy']
    elif damage == 'self_consistent_old_projection':
        folder = next(tmp_path.glob('call-*'))
        wire, proof = project_request(request)
        for name, value in [('wire-request.json', wire), ('projection.json', proof)]:
            (folder / name).write_text(json.dumps(value), encoding='utf-8')
        intent = json.loads((folder / 'intent.json').read_bytes())
        intent['wire_file_sha256'] = sha256((folder / 'wire-request.json').read_bytes()).hexdigest()
        intent['projection_file_sha256'] = sha256((folder / 'projection.json').read_bytes()).hexdigest()
        (folder / 'intent.json').write_text(json.dumps(intent), encoding='utf-8')
    else:
        configuration['input_policy'] = {'old_policy': VERSION, 'unknown': 'unknown',
            'none': None, 'boolean': True, 'list': []}[damage]
    path.write_text(json.dumps(configuration), encoding='utf-8')
    before = inventory(tmp_path)
    with pytest.raises(ValueError, match='source_not_proven'):
        inspect_recovery_source(tmp_path)
    assert inventory(tmp_path) == before
