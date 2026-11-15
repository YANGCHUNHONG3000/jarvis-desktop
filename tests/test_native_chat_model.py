"""Offline native chat requests share CloudClient's real SQLite accounting."""
from copy import deepcopy
import base64
import json

import pytest
import requests

from agent_service import model_images, openai_profile
from agent_service.model import ModelError, request_token_bound
from test_openai_model import FakeSession, setup_client, success
from test_model_images import png


TOOLS = [{'type': 'function', 'function': {'name': 'read_file', 'description': 'Read a file',
          'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}},
                         'required': ['path']}}}]
MESSAGES = [{'role': 'system', 'content': 'Follow the task.'},
            {'role': 'user', 'content': 'Read both files.'}]


def call(identifier='one', *, name='read_file'):
    return {'id': identifier, 'type': 'function',
            'function': {'name': name, 'arguments': '{"path":"notes.txt"}'}}


def completion(*, calls=None, content='The files agree.', finish=None, **options):
    result = success(**options)
    message = {'role': 'assistant', 'content': content}
    if calls is not None:
        message['tool_calls'] = calls
    result.update(id='chatcmpl-offline', object='chat.completion', created=1,
                  choices=[{'index': 0, 'finish_reason': finish or ('tool_calls' if calls else 'stop'),
                            'message': message}])
    return result


def test_native_full_completion_and_multiple_calls_keep_the_fixed_paid_route(setup_client):
    make, ledger, _ = setup_client
    result = completion(calls=[call('one'), call('two')], content=None)
    session = FakeSession(result=result)
    client = make(session)
    assert client.complete_chat(MESSAGES, TOOLS) == result
    body = json.loads(session.posts[0][1]['data'])
    assert body['messages'] == MESSAGES and body['tools'] == TOOLS
    assert body['model'] == openai_profile.MODEL
    assert body['reasoning_effort'] == 'none' and body['store'] is False
    assert body['max_completion_tokens'] == 4096 and body['stream'] is False
    assert not {'response_format', 'thinking', 'max_tokens', 'provider', 'base_url'} & body.keys()
    assert session.posts[0][0] == openai_profile.API + '/chat/completions'
    assert [url for url, _ in session.gets] == [openai_profile.PRICING, openai_profile.FX,
                                              openai_profile.API + '/models']
    assert len(session.posts) == 1 and client.calls == 1
    assert ledger.snapshot()['held_micro'] == 0
    assert ledger.snapshot()['charged_micro'] == 12 * openai_profile.INPUT_RATE + 4 * openai_profile.OUTPUT_RATE


def test_native_text_and_tool_history_are_lossless_and_not_json_wrapped(setup_client):
    make, _, _ = setup_client
    history = MESSAGES + [{'role': 'assistant', 'content': None, 'tool_calls': [call('one'), call('two')]},
                          {'role': 'tool', 'tool_call_id': 'two', 'content': 'Second result'},
                          {'role': 'tool', 'tool_call_id': 'one', 'content': 'First result'}]
    original = deepcopy(history)
    result = completion(content='Plain text, not JSON.')
    session = FakeSession(result=result)
    assert make(session).complete_chat(history, []) == result
    body = json.loads(session.posts[0][1]['data'])
    assert body['messages'] == original == history and 'tools' not in body
    assert 'Return valid JSON' not in str(body)


def test_png_is_transmitted_at_its_history_position_and_budgeted_separately(setup_client):
    make, ledger, _ = setup_client
    raw = png()
    url = 'data:image/png;base64,' + base64.b64encode(raw).decode()
    messages = [{'role': 'developer', 'content': 'Inspect the image.'},
                {'role': 'user', 'content': [{'type': 'text', 'text': 'This window'},
                  {'type': 'image_url', 'image_url': {'url': url, 'detail': 'high'}}]}]
    session = FakeSession(result=completion())
    client = make(session)
    client.complete_chat(messages, TOOLS, max_tokens=64)
    body = json.loads(session.posts[0][1]['data'])
    assert body['messages'] == messages
    body['messages'][1]['content'][1]['image_url']['url'] = ''
    bound = request_token_bound(json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode())
    assert client.last_call['prompt_token_bound'] == bound + model_images.IMAGE_TOKEN_BOUND
    assert client.last_call['image_count'] == 1 and ledger.snapshot()['held_micro'] == 0
    assert url not in repr(client.last_call)


@pytest.mark.parametrize('bad_url', ['https://example.org/image.png', 'file:///secret.png',
                                    'data:image/jpeg;base64,AA==', 'data:image/png;base64,broken'])
def test_remote_non_png_and_invalid_image_inputs_stop_before_network(setup_client, bad_url):
    make, ledger, _ = setup_client
    session = FakeSession()
    messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': bad_url}}]}]
    with pytest.raises(ModelError):
        make(session).complete_chat(messages, [])
    assert session.gets == session.posts == [] and ledger.snapshot()['held_micro'] == 0


@pytest.mark.parametrize('messages,tools', [
    ([], TOOLS),
    ([{'role': 'user', 'content': 'Hello', 'model': 'other'}], TOOLS),
    ([{'role': 'tool', 'tool_call_id': 'orphan', 'content': 'done'}], TOOLS),
    (MESSAGES + [{'role': 'assistant', 'content': None, 'tool_calls': [call()]}], TOOLS),
    (MESSAGES, TOOLS * 2),
    (MESSAGES, [{'type': 'custom', 'custom': {'name': 'shell'}}]),
    (MESSAGES, [{'type': 'function', 'function': {'name': 'bad', 'parameters': {'x': float('nan')}}}]),
    ([{'role': 'user', 'content': [{'type': 'input_audio', 'input_audio': {}}]}], []),
])
def test_invalid_native_structure_is_local(setup_client, messages, tools):
    make, ledger, _ = setup_client
    session = FakeSession()
    with pytest.raises(ModelError):
        make(session).complete_chat(messages, tools)
    assert not session.gets and not session.posts and ledger.snapshot()['held_micro'] == 0


def test_native_requires_authorized_fixed_openai_provider(setup_client):
    make, ledger, permission = setup_client
    permit = json.loads(permission.read_text())
    permit['provider'] = 'deepseek'
    permission.write_text(json.dumps(permit))
    session = FakeSession()
    with pytest.raises(ModelError, match='model_chat_provider_unsupported'):
        make(session).complete_chat(MESSAGES, TOOLS)
    assert not session.gets and not session.posts and ledger.snapshot()['held_micro'] == 0


@pytest.mark.parametrize('failure', ['network', 'usage', 'identity'])
def test_ambiguous_paid_failure_retains_hold_without_retry(setup_client, failure):
    make, ledger, _ = setup_client
    result = completion(usage={} if failure == 'usage' else None,
                        model='wrong-model' if failure == 'identity' else None)
    session = FakeSession(result=result)
    if failure == 'network':
        def post(url, **kwargs):
            session.posts.append((url, kwargs))
            raise requests.Timeout('offline failure')
        session.post = post
    client = make(session)
    with pytest.raises(ModelError):
        client.complete_chat(MESSAGES, TOOLS)
    assert len(session.posts) == 1 and client.calls == 1
    assert ledger.snapshot()['held_micro'] == client.last_call['reserved_micro'] > 0
    assert ledger.snapshot()['charged_micro'] == 0


@pytest.mark.parametrize('result', [completion(finish='length'), completion(finish='content_filter'),
    completion(calls=[call(name='undeclared')]), completion(calls=[call(), call()]),
    completion(calls=[call()], finish='stop'), completion(content=None),
    completion(calls={}), completion(calls='')])
def test_known_usage_is_settled_but_incomplete_or_invalid_turns_are_not_returned(setup_client, result):
    make, ledger, _ = setup_client
    session = FakeSession(result=result)
    client = make(session)
    with pytest.raises(ModelError, match='model_chat_response_incomplete'):
        client.complete_chat(MESSAGES, TOOLS)
    assert client.last_call['state'] == 'settled'
    assert ledger.snapshot()['held_micro'] == 0 and ledger.snapshot()['charged_micro'] > 0


def test_native_bound_violation_uses_existing_accounting_fault_path(setup_client):
    make, ledger, _ = setup_client
    session = FakeSession(result=completion(usage={'prompt_tokens': 1, 'completion_tokens': 65, 'total_tokens': 66}))
    client = make(session)
    with pytest.raises(ModelError, match='model_usage_exceeds_request_bound'):
        client.complete_chat(MESSAGES, TOOLS, max_tokens=64)
    assert client.last_call['state'] == 'accounting_fault'
    with ledger._transaction(write=False) as db:
        assert db.execute('SELECT fault_code FROM budget_faults').fetchall() == [('request_bound_exceeded',)]


def test_native_context_and_cancel_checks_precede_paid_request(setup_client):
    make, ledger, _ = setup_client
    session = FakeSession()
    with pytest.raises(ModelError, match='model_input_exceeds_context'):
        make(session).complete_chat([{'role': 'user', 'content': 'x' * 272000}], [])
    with pytest.raises(ModelError, match='model_cancelled_before_request'):
        make(session, should_stop=lambda: True).complete_chat(MESSAGES, TOOLS)
    assert not session.gets and not session.posts and ledger.snapshot()['held_micro'] == 0
