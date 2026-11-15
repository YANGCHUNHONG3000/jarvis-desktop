import json
from hashlib import sha256
from pathlib import Path
import requests
import pytest

from agent_service.dsh_native_gateway import NativeGateway, serve, completion_chunks, input_policy
from agent_service.dsh_native_input import JSON_SHAPES_VERSION, VERSION, project_request, restore_readonly_content
from agent_service.model import ModelError
from agent_service.openai_profile import MODEL


def body():
    return {'model': MODEL, 'messages': [{'role': 'user', 'content': 'Read the workspace.'}], 'tools': []}


def reply():
    return {'id': 'chatcmpl-test', 'created': 1, 'model': MODEL, 'object': 'chat.completion',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Done'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 12, 'completion_tokens': 2, 'total_tokens': 14}}


class Client:
    count = 0
    last_call = {'state': 'settled', 'test_double': True}
    def complete_chat(self, messages, tools, max_tokens):
        self.count += 1
        return reply()


def test_http_and_sse_share_one_paid_result(tmp_path):
    client = Client()
    gw = NativeGateway(tmp_path, client_factory=lambda: client)
    with serve(gw) as url:
        headers = {'Authorization': 'Bearer ' + gw.token}
        assert requests.post(url + '/v1/chat/completions', json=body()).status_code == 403
        first = requests.post(url + '/v1/chat/completions', headers=headers, json=body())
        assert first.json() == reply()
        second = requests.post(url + '/v1/chat/completions', headers=headers, json={**body(), 'stream': True})
        assert 'data: [DONE]' in second.text and '"total_tokens":14' in second.text
        assert client.count == 1
    reopened = NativeGateway(tmp_path, client_factory=lambda: client)
    assert reopened.complete(body()) == reply() and client.count == 1


@pytest.mark.parametrize('damaged', ['intent.json', 'request.json', 'response.json'])
@pytest.mark.parametrize('restart', [False, True])
def test_partial_or_changed_proof_blocks_different_prompt(tmp_path, damaged, restart):
    client = Client()
    gw = NativeGateway(tmp_path, client_factory=lambda: client)
    gw.complete(body())
    folder = next(tmp_path.glob('call-*'))
    (folder / damaged).write_text('{', encoding='utf-8')
    if restart:
        gw = NativeGateway(tmp_path, client_factory=lambda: client)
    else:
        with pytest.raises(ValueError):
            gw.complete(body())
    with pytest.raises(ValueError, match='unknown_no_replay'):
        gw.complete({**body(), 'messages': [{'role': 'user', 'content': 'different'}]})
    assert client.count == 1


def test_model_timeout_locks_job_and_preserves_pending(tmp_path):
    class Broken(Client):
        last_call = {'state': 'pending', 'reservation_id': 'fake-hold'}
        def complete_chat(self, *args, **kwargs):
            self.count += 1
            raise ModelError('model_network_failed')
    client = Broken()
    gw = NativeGateway(tmp_path, client_factory=lambda: client)
    with pytest.raises(ValueError): gw.complete(body())
    with pytest.raises(ValueError): NativeGateway(tmp_path, client_factory=lambda: client).complete(body())
    failure = json.loads(next(tmp_path.glob('call-*/failed.json')).read_text())
    assert failure['ledger']['state'] == 'pending' and client.count == 1


def test_multiple_native_calls_and_refusal_preserved():
    value = reply()
    value['choices'][0].update(finish_reason='tool_calls', message={'role': 'assistant', 'content': None,
        'tool_calls': [{'id': f'call{i}', 'type': 'function', 'function': {'name': 'read', 'arguments': '{}'}} for i in range(2)]})
    chunks = list(completion_chunks(value))
    assert [c['index'] for c in chunks[0]['choices'][0]['delta']['tool_calls']] == [0, 1]
    value['choices'][0].update(finish_reason='stop', message={'role': 'assistant', 'content': None, 'refusal': 'Cannot'})
    assert list(completion_chunks(value))[0]['choices'][0]['delta']['refusal'] == 'Cannot'


@pytest.mark.parametrize('field,value', [('temperature', .7), ('top_p', .5), ('parallel_tool_calls', False), ('model', 'other'), ('store', True)])
def test_unsupported_semantics_rejected_before_model(tmp_path, field, value):
    client = Client()
    with pytest.raises(ValueError):
        NativeGateway(tmp_path, client_factory=lambda: client).complete({**body(), field: value})
    assert client.count == 0


def test_windows_unknown_blocks_new_model_request(tmp_path):
    class Windows:
        def tool_handler(self, value): raise ModelError('windows_unknown')
    gw = NativeGateway(tmp_path, client_factory=Client, windows=Windows())
    with pytest.raises(ValueError): gw.windows_call({'name': 'desktop_step', 'arguments': {}, 'call_id': 'a'})
    with pytest.raises(ValueError, match='unknown_no_replay'): gw.complete(body())


def test_fake_receipt_cannot_be_reopened_as_production(tmp_path):
    NativeGateway(tmp_path, client_factory=Client).complete(body())
    with pytest.raises(ValueError, match='configuration_changed'):
        NativeGateway(tmp_path)


def snapshot_body():
    from test_dsh_native_input import DESKTOP_SNAPSHOT, desktop_content, pair
    return {**body(), 'messages': body()['messages'] + pair('desktop', DESKTOP_SNAPSHOT, desktop_content())}


def test_explicit_input_policy_is_transport_bound_and_cached_without_replaying(tmp_path):
    class Capturing(Client):
        def complete_chat(self, messages, tools, max_tokens):
            self.messages = messages
            return super().complete_chat(messages, tools, max_tokens)
    client = Capturing()
    request = snapshot_body()
    gateway = NativeGateway(tmp_path, client_factory=lambda: client, input_policy=JSON_SHAPES_VERSION)
    gateway.complete(request)
    assert restore_readonly_content(client.messages[-1]['content']) == request['messages'][-1]['content']
    assert json.loads(next(tmp_path.glob('call-*/request.json')).read_bytes()) == request
    assert json.loads((tmp_path / 'transport.json').read_bytes())['input_policy'] == JSON_SHAPES_VERSION
    assert NativeGateway(tmp_path, client_factory=lambda: client,
        input_policy=JSON_SHAPES_VERSION).complete(request) == reply()
    assert client.count == 1
    for changed in (None, VERSION):
        with pytest.raises(ValueError, match='configuration_changed'):
            NativeGateway(tmp_path, client_factory=lambda: client, input_policy=changed)
    assert client.count == 1


def test_legacy_transport_and_projection_keep_exact_default_policy(tmp_path):
    client = Client()
    request = snapshot_body()
    gateway = NativeGateway(tmp_path, client_factory=lambda: client)
    gateway.complete(request)
    config = json.loads((tmp_path / 'transport.json').read_bytes())
    assert 'input_policy' not in config and input_policy(config) == VERSION
    proof = json.loads(next(tmp_path.glob('call-*/projection.json')).read_bytes())
    assert proof == project_request(request)[1]
    config['schema'] = 1
    del config['max_preflight_attempts']
    (tmp_path / 'transport.json').write_text(json.dumps(config), encoding='utf-8')
    assert NativeGateway(tmp_path, client_factory=lambda: client).complete(request) == reply()
    assert client.count == 1


@pytest.mark.parametrize('invalid', ['', 'unknown', False, 2, [], {}, None])
def test_transport_policy_rejects_unknown_and_nonstring_values(tmp_path, invalid):
    with pytest.raises(ValueError, match='input_policy_invalid'):
        input_policy({'input_policy': invalid})
    if invalid is not None:
        with pytest.raises(ValueError, match='input_policy_invalid'):
            NativeGateway(tmp_path, client_factory=Client, input_policy=invalid)
    assert not (tmp_path / 'transport.json').exists()


def test_self_consistent_alternate_projection_cannot_override_bound_transport_policy(tmp_path):
    client = Client()
    request = snapshot_body()
    NativeGateway(tmp_path, client_factory=lambda: client, input_policy=JSON_SHAPES_VERSION).complete(request)
    folder = next(tmp_path.glob('call-*'))
    wire, proof = project_request(request)
    for name, value in [('wire-request.json', wire), ('projection.json', proof)]:
        (folder / name).write_text(json.dumps(value), encoding='utf-8')
    intent = json.loads((folder / 'intent.json').read_bytes())
    intent['wire_file_sha256'] = sha256((folder / 'wire-request.json').read_bytes()).hexdigest()
    intent['projection_file_sha256'] = sha256((folder / 'projection.json').read_bytes()).hexdigest()
    (folder / 'intent.json').write_text(json.dumps(intent), encoding='utf-8')
    gateway = NativeGateway(tmp_path, client_factory=lambda: client, input_policy=JSON_SHAPES_VERSION)
    with pytest.raises(ValueError, match='unknown_no_replay'):
        gateway.complete(request)
    assert client.count == 1
