"""Use the real pinned upstream loop, with deterministic parent transports."""
import json
from pathlib import Path
import subprocess
import time

import pytest

from agent_service import dsh_runtime as runtime


@pytest.fixture(scope='module')
def spec():
    return runtime.runtime_spec()


def init(**overrides):
    return dict(task='Observe the authorized window, then report.',
                system='Use the provided bounded tools.', model='offline-fake',
                max_steps=4, tool_specs=[dict(name='desktop_observe',
                    description='Observe the authorized window.',
                    parameters=dict(type='object', properties={}, additionalProperties=False))],
                **overrides)


def text(value='Done.'):
    return {'turn': {'type': 'text', 'text': value},
            'usage': {'prompt_tokens': 12, 'completion_tokens': 3}}


def observe(call='call-1', arguments=None):
    return {'turn': {'type': 'tool_call', 'id': call, 'name': 'desktop_observe',
                     'arguments': {} if arguments is None else arguments}}


def test_real_upstream_loop_feedback_and_usage(spec):
    models, tools = [], []

    def model(payload):
        models.append(payload)
        return observe() if len(models) == 1 else text()

    def tool(payload):
        tools.append(payload)
        return {'window': 'authorized', 'state': 'ready'}

    result = runtime.DSHProcess(spec).run(init(), model, tool, timeout_seconds=15)
    assert result['status'] == 'completed'
    assert (result['model_calls'], result['tool_calls']) == (2, 1)
    assert result['answer'] == 'Done.'
    assert tools[0]['call_id'] == 'call-1'
    history = models[1]['messages']
    assert [item['role'] for item in history] == ['system', 'user', 'assistant', 'tool']
    assert history[-1]['toolCallId'] == 'call-1'
    assert json.loads(history[-1]['content'][0]['text'])['state'] == 'ready'
    event_types = [event['type'] for event in result['session_events']]
    assert event_types.count('step/start') == 2
    assert event_types.count('tool/call') == event_types.count('tool/result') == 1
    assistant = [event for event in result['session_events'] if event['type'] == 'assistant/message']
    assert assistant[-1]['data']['usage'] == {'inputTokens': 12, 'outputTokens': 3}
    assert models[0]['tools'][0]['name'] == 'desktop_observe'


def test_real_loop_and_model_bridge_accounting_protocol_integrate(spec, tmp_path):
    from agent_service.dsh_model import DSHModel
    from agent_service import openai_profile

    class AccountedClient:
        def __init__(self):
            self.requests, self.ledger = [], []
            self.last_call = None

        def complete(self, system, user, *, max_tokens):
            assert max_tokens == 1024
            self.requests.append(json.loads(user))
            number = len(self.requests)
            self.last_call = {'state': 'settled', 'provider': 'openai',
                'model': openai_profile.MODEL, 'returned_model': openai_profile.MODEL,
                'reservation_id': f'offline-{number}', 'charged_micro': 180,
                'usage': {'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13}}
            self.ledger.append(dict(self.last_call))
            return ({'type': 'tool_call', 'id': 'integration-call',
                     'name': 'desktop_observe', 'arguments': {}}
                    if number == 1 else {'type': 'text', 'text': 'Accounted observation complete.'})

    client = AccountedClient()
    model = DSHModel(tmp_path / 'model-evidence', client)
    request = init()
    request['model'] = openai_profile.MODEL
    result = runtime.DSHProcess(spec).run(request, model.complete,
        lambda _: {'state': 'native-observation-ready'}, timeout_seconds=15)
    assert result['status'] == 'completed'
    assert result['answer'] == 'Accounted observation complete.'
    assert len(client.requests) == len(client.ledger) == result['model_calls'] == 2
    history = client.requests[1]['messages']
    assert history[-1]['role'] == 'tool'
    assert history[-1]['content'][0] == {'type': 'json', 'value': {'state': 'native-observation-ready'}}
    assert 'receipt' not in json.dumps(history)
    results = sorted(model.evidence_root.glob('call-*/result.json'))
    assert len(results) == 2
    assert all(json.loads(path.read_text())['state'] == 'completed' for path in results)
    assert all(json.loads(path.read_text())['proof_kind'] == 'test_double' for path in results)


def test_parent_refusal_can_inform_next_model_turn(spec):
    count = 0

    def model(payload):
        nonlocal count
        count += 1
        if count == 1:
            return observe()
        assert 'scope_denied' in payload['messages'][-1]['content'][0]['text']
        return text('Scope refused; stopped.')

    result = runtime.DSHProcess(spec).run(init(), model,
        lambda _: {'status': 'rejected', 'code': 'scope_denied', 'effects': 'none'}, timeout_seconds=15)
    assert result['answer'] == 'Scope refused; stopped.'
    assert result['tool_calls'] == 1


def test_unknown_parent_exception_stops_without_followup(spec):
    calls = []

    def model(payload):
        calls.append(payload)
        return observe()

    def unknown(_):
        raise runtime.DSHRuntimeError('UNKNOWN external outcome; do not replay')

    with pytest.raises(runtime.DSHRuntimeError, match='UNKNOWN external outcome'):
        runtime.DSHProcess(spec).run(init(), model, unknown, timeout_seconds=15)
    assert len(calls) == 1


def test_step_limit_does_not_send_extra_model_rpc(spec):
    calls = []

    def model(payload):
        calls.append(payload)
        return observe(f'call-{len(calls)}')

    request = init()
    request['max_steps'] = 2
    result = runtime.DSHProcess(spec).run(request, model, lambda _: {'state': 'ready'}, timeout_seconds=15)
    assert result['status'] == 'failed'
    assert result['model_calls'] == len(calls) == 2
    assert result['tool_calls'] == 2
    assert any('step limit' in error for error in result['errors'])


@pytest.mark.parametrize('turn', [
    {'type': 'tool_call', 'id': 'c', 'name': 'shell', 'arguments': {}},
    {'type': 'tool_call', 'id': 'c', 'name': 'desktop_observe', 'arguments': []},
    {'type': 'tool_call', 'id': '', 'name': 'desktop_observe', 'arguments': {}},
    {'type': 'text', 'text': 15},
    {'type': 'other'},
])
def test_malformed_model_turn_never_reaches_tool(spec, turn):
    invoked = []
    result = runtime.DSHProcess(spec).run(init(), lambda _: {'turn': turn},
        lambda value: invoked.append(value), timeout_seconds=15)
    assert result['status'] == 'failed'
    assert not invoked
    assert result['model_calls'] == 1


def test_tool_schema_refuses_extra_arguments_before_parent(spec):
    models = []
    invoked = []

    def model(payload):
        models.append(payload)
        return observe(arguments={'unexpected': True}) if len(models) == 1 else text('Invalid arguments refused.')

    result = runtime.DSHProcess(spec).run(init(), model,
        lambda value: invoked.append(value), timeout_seconds=15)
    assert result['status'] == 'completed'
    assert not invoked
    assert models[1]['messages'][-1]['isError'] is True


def test_forbidden_catalog_fails_before_any_parent_rpc(spec):
    request = init()
    request['tool_specs'][0]['name'] = 'shell'
    invoked = []
    with pytest.raises(runtime.DSHRuntimeError, match='forbidden tool catalog'):
        runtime.DSHProcess(spec).run(request, invoked.append, invoked.append, timeout_seconds=15)
    assert not invoked


def test_parent_cancel_prevents_model_rpc(spec):
    invoked = []
    with pytest.raises(runtime.DSHRuntimeError, match='cancelled'):
        runtime.DSHProcess(spec).run(init(), invoked.append, invoked.append,
                                   should_stop=lambda: True, timeout_seconds=15)
    assert not invoked


def test_child_environment_excludes_credentials_and_node_options(monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-sensitive-placeholder')
    monkeypatch.setenv('NODE_OPTIONS', '--require malicious.cjs')
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'test-other-placeholder')
    env = runtime.child_environment()
    assert not {'OPENAI_API_KEY', 'NODE_OPTIONS', 'DEEPSEEK_API_KEY'} & env.keys()
    assert set(map(str.upper, env)) <= {'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'NODE_NO_WARNINGS'}


def test_runtime_changed_lock_fails_closed(tmp_path):
    (tmp_path / 'package-lock.json').write_text('{}', encoding='utf-8')
    with pytest.raises(runtime.DSHRuntimeError, match='lockfile'):
        runtime.runtime_spec(tmp_path)


def test_runtime_changed_package_tree_fails_closed(tmp_path, monkeypatch):
    lock = tmp_path / 'package-lock.json'
    lock.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(runtime, 'LOCK_SHA256', runtime.sha256(lock.read_bytes()).hexdigest())
    (tmp_path / 'node_modules').mkdir()
    with pytest.raises(runtime.DSHRuntimeError, match='package tree'):
        runtime.runtime_spec(tmp_path)


def test_node_command_grants_no_write_child_addon_or_global_paths(spec):
    command = spec.command()
    assert '--permission' in command
    assert not any(arg.startswith(('--allow-fs-write', '--allow-child-process', '--allow-addons', '--allow-worker')) for arg in command)
    assert '--allow-fs-read=*' not in command
    assert command[-2:] == [str(runtime.BRIDGE), str(spec.root)]


def transport_spec(tmp_path, spec, program):
    script = tmp_path / 'transport-fixture.mjs'
    script.write_text("import {createInterface} from 'node:readline';\n"
        "const input=createInterface({input:process.stdin,crlfDelay:Infinity});\n"
        "const reader=input[Symbol.asyncIterator](); await reader.next();\n"
        "const message=i=>({protocol:'jarvis-dsh-v1',kind:'request',id:'r'+i,"
        "request_kind:'model',payload:{request_id:'r'+i}});\n" + program, encoding='utf-8')

    class FakeSpec:
        root = tmp_path

        def command(self):
            return [str(spec.node), '--permission', f'--allow-fs-read={tmp_path}', str(script)]

    return FakeSpec()


def test_parent_protocol_hard_caps_requests_independently_of_child(spec, tmp_path):
    fixture = transport_spec(tmp_path, spec,
        "for(let i=1;i<=9;i++){process.stdout.write(JSON.stringify(message(i))+'\\n'); await reader.next();}\n")
    calls = []
    with pytest.raises(runtime.DSHRuntimeError, match='parent request limit'):
        runtime.DSHProcess(fixture).run(init(), lambda p: calls.append(p),
                                       lambda _: {}, timeout_seconds=15)
    assert len(calls) == 8


def test_stdout_flood_fails_closed_without_parent_handler(spec, tmp_path):
    fixture = transport_spec(tmp_path, spec,
        "for(let i=1;i<=300;i++)process.stdout.write(JSON.stringify(message(i))+'\\n');\n"
        "await reader.next();\n")
    calls = []
    with pytest.raises(runtime.DSHRuntimeError, match='queue overflow'):
        runtime.DSHProcess(fixture).run(init(), lambda p: calls.append(p),
            lambda _: {}, timeout_seconds=15, on_event=lambda _: time.sleep(.8))
    assert not calls


def test_all_dns_query_entrypoints_are_blocked_without_network(spec, tmp_path):
    # Execute the exact production guard prefix. Check identity before invoking
    # any query, so a regression fails without issuing a DNS/network request.
    prefix = runtime.BRIDGE.read_text(encoding='utf-8').split('const input = createInterface', 1)[0]
    script = tmp_path / 'network-guard-probe.mjs'
    script.write_text(prefix + r'''
import dnsPromises, {resolveTxt as namedPromiseTxt} from 'node:dns/promises';
import {resolveMx as namedMx, lookupService as namedLookupService} from 'node:dns';
let checked = 0;
for (const target of [dns, dnsPromises, new dns.Resolver(), new dnsPromises.Resolver()]) {
  const names = new Set([...Object.getOwnPropertyNames(target),
    ...Object.getOwnPropertyNames(Object.getPrototypeOf(target))]);
  for (const name of names) {
    if (!/^(?:lookup|resolve|reverse)/.test(name) || typeof target[name] !== 'function') continue;
    if (target[name] !== denyNetwork) throw new Error(`unblocked DNS query: ${name}`);
    try { target[name](); throw new Error('query did not throw'); }
    catch (error) { if (!error.message.includes('DSH child network disabled')) throw error; }
    checked += 1;
  }
}
for (const query of [namedPromiseTxt, namedMx, namedLookupService]) {
  if (query !== denyNetwork) throw new Error('named DNS binding bypassed guard');
  checked += 1;
}
process.stdout.write(JSON.stringify({checked}));
''', encoding='utf-8')
    result = subprocess.run([str(spec.node), '--permission', f'--allow-fs-read={tmp_path}',
                             str(script)], capture_output=True, text=True, check=True,
                            timeout=10, env=runtime.child_environment())
    assert json.loads(result.stdout)['checked'] >= 67
