"""Strict original-session history gate before any model client is created."""
from copy import deepcopy
import json

import pytest

from agent_service.dsh_native_gateway import NativeGateway
from test_dsh_native_gateway import body, Client, reply


HISTORY = [
    {'role': 'user', 'content': 'Save the requested report.'},
    {'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': 'write-one', 'type': 'function', 'function': {'name': 'write', 'arguments': '{"file_path":"report.txt"}'}}]},
    {'role': 'tool', 'tool_call_id': 'write-one', 'content': 'Written successfully.'},
]


def resumed():
    return {**body(), 'messages': [{'role': 'system', 'content': 'New read-only policy.'},
        *deepcopy(HISTORY), {'role': 'user', 'content': 'Continue using only reads.'}]}


def test_matching_official_history_continues_and_remains_bound_for_later_calls(tmp_path):
    client = Client()
    history = deepcopy(HISTORY)
    gateway = NativeGateway(tmp_path, client_factory=lambda: client, expected_history=history)
    history[0]['content'] = 'caller mutation must not affect bound proof'
    assert gateway.complete(resumed()) == reply()
    followup = resumed()
    followup['messages'] += [{'role': 'assistant', 'content': 'Read confirmed.'}]
    assert gateway.complete(followup) == reply() and client.count == 2
    config = json.loads((tmp_path / 'transport.json').read_text('utf-8'))
    assert len(config['expected_history_sha256']) == 64
    reopened = NativeGateway(tmp_path, client_factory=lambda: client, expected_history=HISTORY)
    assert reopened.complete(resumed()) == reply() and client.count == 2
    with pytest.raises(ValueError, match='configuration_changed'):
        NativeGateway(tmp_path, client_factory=lambda: client)


@pytest.mark.parametrize('change', ['truncated', 'task', 'tool_id', 'result', 'no_continuation',
                                  'assistant_continuation', 'empty_continuation'])
def test_history_mismatch_stops_before_client_or_request_intent(tmp_path, change):
    called = []
    gateway = NativeGateway(tmp_path, client_factory=lambda: called.append('created'), expected_history=HISTORY)
    request = resumed()
    if change == 'truncated':
        del request['messages'][1]
    elif change == 'task':
        request['messages'][1]['content'] = 'different task'
    elif change == 'tool_id':
        request['messages'][3]['tool_call_id'] = 'different-call'
    elif change == 'result':
        request['messages'][3]['content'] = 'summarized result'
    elif change == 'no_continuation':
        request['messages'].pop()
    elif change == 'assistant_continuation':
        request['messages'][-1]['role'] = 'assistant'
    else:
        request['messages'][-1]['content'] = ''
    with pytest.raises(ValueError, match='resume_history_changed'):
        gateway.complete(request)
    assert not called and not list(tmp_path.glob('call-*'))


def test_changed_expected_history_cannot_reuse_same_transport(tmp_path):
    NativeGateway(tmp_path, client_factory=Client, expected_history=HISTORY)
    changed = deepcopy(HISTORY)
    changed[0]['content'] = 'different source'
    with pytest.raises(ValueError, match='configuration_changed'):
        NativeGateway(tmp_path, client_factory=Client, expected_history=changed)
