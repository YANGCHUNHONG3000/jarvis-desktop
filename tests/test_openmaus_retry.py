"""Offline explicit-rejection recovery; no Node, cloud or production proof creation."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import openmaus_dispatch as dispatch, openmaus_runtime as runtime
from test_openmaus_dispatch import prepared, OfflineTransport, put


@pytest.fixture
def rejected(prepared, monkeypatch):
    p = prepared
    package = p.runtime_root / 'package'
    for name, data in {'LICENSE': b'offline license fixture', 'dist-server/index.js': b'patched offline index',
                       'dist-server/mcp-server.js': b'patched offline mcp'}.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    original = runtime._tree(package)
    original['dist-server/index.js'] = sha256(b'original offline index').hexdigest()
    original['dist-server/mcp-server.js'] = sha256(b'original offline mcp').hexdigest()
    # Only this synthetic pytest package is pinned; no actual runtime is admitted.
    monkeypatch.setattr(runtime, 'PACKAGE_TREE_SHA256', runtime._tree_digest(original))
    guard = p.runtime_root / 'openmaus_node_guard.cjs'
    guard.write_bytes(b'offline guard fixture')
    config = p.runtime_root / 'home/.openmausbot/config.json'
    put(config, runtime._config(SimpleNamespace(gateway_port=12345, gateway_token='x' * 40)))
    put(p.runtime_root / 'runtime-manifest.json', {'schema': 1, 'version': runtime.VERSION,
        'commit': runtime.COMMIT, 'archive_sha256': runtime.ARCHIVE_SHA256,
        'source_index_sha256': runtime.INDEX_SHA256, 'original_files': original,
        'files': runtime._tree(package), 'mcp_tools': list(runtime.MCP_TOOLS),
        'guard_sha256': sha256(guard.read_bytes()).hexdigest(),
        'runtime_config_sha256': sha256(config.read_bytes()).hexdigest(), 'gateway_port': 12345})

    class InitialTransport(OfflineTransport):
        def call(self, name, arguments, **kwargs):
            value = super().call(name, arguments, **kwargs)
            if name == 'create_task':
                value.update(success=True, targetId='offline-bot', targetType='bot')
            if name == 'create_bot':
                value['success'] = True
            return value

    client = InitialTransport(p)
    targets = dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    error = 'error: upstream HTTP 400: {"error":{"code":"gateway_request_not_armed"}}'
    observation = {'state': 'failed', 'status': 'failed', 'targetType': 'bot',
        'targetId': targets['bot_id'], 'taskId': targets['task_id'], 'messages': [
            {'role': 'user', 'kind': 'text', 'text': p.job['prompt']},
            {'role': 'bot', 'kind': 'activity', 'tool': {'name': error, 'ok': False, 'terminal': True}},
            {'role': 'bot', 'kind': 'digest', 'text': '[digest] · no tool activity observed in this turn'}],
        'target': {'id': targets['bot_id'], 'activeTaskId': targets['task_id'], 'busy': False,
                   'modelSelection': {'instanceId': runtime.INSTANCE, 'model': runtime.MODEL},
                   'tasks': [{'taskId': targets['task_id'], 'usage': {'costUsd': None, 'input': 0,
                       'output': 0, 'turns': 1, 'lastTurn': {'costUsd': None, 'input': 0, 'output': 0}}}]},
        'job': {'state': 'idle', 'threadId': targets['task_id'], 'scope': 'job', 'nodes': [],
                'roots': [], 'needsInput': [], 'hidden': 0, 'conversation': {'busy': False, 'queued': 0},
                'counts': dict.fromkeys(('cancelled', 'completed', 'failed', 'needsInput', 'queued', 'running', 'waiting'), 0)}}
    observation_path = p.root / 'observation-offline.json'
    put(observation_path, observation)
    put(p.gateway / 'stopped.json', {'schema': 1, 'proof_kind': 'production', 'state': 'stopped',
        'calls_claimed': 0, 'unknown': False, 'automatic_tasks': False})
    put(p.root / 'process.json', {'pid': 123456, 'automatic_tasks': False, 'runtime_root': str(p.runtime_root)})
    put(p.root / 'process-stopped.json', {'pid': 123456, 'returncode': 1})
    health = {'offline_fixture': True, 'healthy': True}
    put(p.root / 'health.json', health)
    rpc_values = [None, health, json.loads((p.root / 'bot.json').read_text()),
                  json.loads((p.root / 'task.json').read_text()),
                  json.loads((p.root / 'dispatched.json').read_text()), observation]
    rpc_arguments = [('get_system_health', {}), *client.calls,
        ('wait_for_conversation', {'target_type': 'bot', 'target_id': targets['bot_id'],
          'task_id': targets['task_id'], 'scope': 'job', 'timeout_seconds': 30})]
    for index in range(6):
        request = {'jsonrpc': '2.0', 'id': index + 1, 'method': 'initialize', 'params': {}}
        response = {'jsonrpc': '2.0', 'id': index + 1, 'result': {'serverInfo': {'name': 'offline'}}}
        if index:
            name, arguments = rpc_arguments[index - 1]
            request.update(method='tools/call', params={'name': name, 'arguments': arguments})
            response['result'] = {'content': [{'type': 'text', 'text': json.dumps(rpc_values[index])}]}
        put(client.root / ('rpc-%04d-intent.json' % (index + 1)), request)
        put(client.root / ('rpc-%04d-response.json' % (index + 1)), response)
    baseline = p.root.parent / 'ledger-before.json'
    put(baseline, dispatch._ledger_snapshot())
    return SimpleNamespace(p=p, baseline=baseline, observation=observation,
                           observation_path=observation_path, client=client)


def prepare(r, root=None, store=None):
    p = r.p
    return dispatch.prepare_rejected_retry(root or p.root, p.base, store or p.store, ledger_before=r.baseline)


def test_prepare_claims_one_identical_child_and_preserves_all_parent_files(rejected):
    r, p = rejected, rejected.p
    previous = {path: path.read_bytes() for path in p.root.rglob('*') if path.is_file()}
    original_calls = deepcopy(r.client.calls)
    child = prepare(r)
    assert child == dict(p.job, root=str(p.root / 'rejected-retry'), retry_of=str(p.root))
    assert dispatch.load_job(child['root'], p.base, p.store) == child
    assert all(path.read_bytes() == raw for path, raw in previous.items())
    assert r.client.calls == original_calls
    assert not (Path(child['root']) / 'dispatch-intent.json').exists()
    intent = json.loads((p.root / 'rejected-retry-intent.json').read_text())
    assert intent['ledger_after'] == dispatch._ledger_snapshot()
    assert intent['ledger_unchanged'] is True
    with pytest.raises(dispatch.DispatchError, match='already_claimed'):
        prepare(r)
    with pytest.raises(dispatch.DispatchError, match='already_claimed'):
        prepare(r, root=Path(child['root']))


def test_child_load_allows_later_legitimate_shared_ledger_rows(rejected):
    r, p = rejected, rejected.p
    child = prepare(r)
    p.ledger.reserve(100, 'e' * 64)
    assert dispatch.load_job(child['root'], p.base, p.store) == child


@pytest.mark.parametrize('change', ['paid-intent', 'calls-count', 'unknown', 'not-stopped', 'test-double',
                                   'returned', 'admitted', 'process-live', 'wrong-pid', 'wrong-runtime',
                                   'failed-unknown', 'wrong-error', 'wrong-target', 'wrong-task',
                                   'assistant-return', 'actual-tool', 'missing-digest', 'usage-nonzero',
                                   'queued-work', 'more-observations', 'extra-rpc', 'rpc-response-missing',
                                   'rpc-send-different-prompt', 'runtime-file', 'runtime-guard', 'tools-on',
                                   'source-changed', 'ledger-changed', 'baseline-changed'])
def test_any_nonexplicit_or_unknown_effect_rejects_before_retry_intent(rejected, change):
    r, p = rejected, rejected.p
    obs = deepcopy(r.observation)
    stopped = json.loads((p.gateway / 'stopped.json').read_text())
    if change == 'paid-intent':
        put(p.gateway / 'call-01/intent.json', {'state': 'pending'})
    elif change in ('calls-count', 'unknown', 'not-stopped', 'test-double'):
        key, value = {'calls-count': ('calls_claimed', 1), 'unknown': ('unknown', True),
                      'not-stopped': ('state', 'running'), 'test-double': ('proof_kind', 'test_double')}[change]
        stopped[key] = value
        put(p.gateway / 'stopped.json', stopped)
    elif change in ('returned', 'admitted'):
        put(p.root / (change + '.json'), {'state': 'not_retryable'})
    elif change == 'process-live':
        (p.root / 'process-stopped.json').unlink()
    elif change == 'wrong-pid':
        put(p.root / 'process-stopped.json', {'pid': 999, 'returncode': 1})
    elif change == 'wrong-runtime':
        path = p.root / 'dispatch-intent.json'
        value = json.loads(path.read_text()); value['runtime_manifest_sha256'] = '0' * 64; put(path, value)
    elif change == 'failed-unknown':
        obs['state'] = 'unknown'
    elif change == 'wrong-error':
        obs['messages'][1]['tool']['name'] = 'network connection ended after unknown request'
    elif change == 'wrong-target':
        obs['targetId'] = 'different-bot'
    elif change == 'wrong-task':
        obs['taskId'] = 'different-task'
    elif change == 'assistant-return':
        obs['messages'].append({'role': 'assistant', 'kind': 'text', 'text': 'some result'})
    elif change == 'actual-tool':
        obs['messages'][1]['tool']['name'] = 'read_file'
    elif change == 'missing-digest':
        obs['messages'].pop()
    elif change == 'usage-nonzero':
        obs['target']['tasks'][0]['usage']['input'] = 1
    elif change == 'queued-work':
        obs['job']['conversation']['queued'] = 1
    elif change == 'more-observations':
        put(p.root / 'observation-other.json', obs)
    elif change == 'extra-rpc':
        put(r.client.root / 'rpc-0007-intent.json', {'method': 'unknown tool'})
    elif change == 'rpc-response-missing':
        (r.client.root / 'rpc-0006-response.json').unlink()
    elif change == 'rpc-send-different-prompt':
        path = r.client.root / 'rpc-0005-intent.json'
        value = json.loads(path.read_text()); value['params']['arguments']['text'] += 'changed'; put(path, value)
    elif change == 'runtime-file':
        (p.runtime_root / 'package/dist-server/index.js').write_bytes(b'changed runtime')
    elif change == 'runtime-guard':
        (p.runtime_root / 'openmaus_node_guard.cjs').write_bytes(b'changed guard')
    elif change == 'tools-on':
        path = p.runtime_root / 'home/.openmausbot/config.json'
        value = json.loads(path.read_text()); value['instances'][runtime.INSTANCE]['config']['tools'] = True; put(path, value)
    elif change == 'source-changed':
        p.source['sha256'] = 'e' * 64
    elif change == 'ledger-changed':
        p.ledger.reserve(100, 'e' * 64)
    else:
        put(r.baseline, {'reservations': [['not the original']], 'budget_faults': []})
    if obs != r.observation:
        put(r.observation_path, obs)
    with pytest.raises((ValueError, OSError)):
        prepare(r)
    assert not (p.root / 'rejected-retry-intent.json').exists()
    assert not (p.root / 'rejected-retry').exists()


@pytest.mark.parametrize('change', ['child-prompt', 'parent-observation', 'parent-gateway',
                                   'intent-child-hash', 'baseline', 'claim'])
def test_child_reloads_only_with_all_frozen_parent_proofs_intact(rejected, change):
    r, p = rejected, rejected.p
    child = prepare(r)
    if change == 'child-prompt':
        value = dict(child, prompt=child['prompt'] + ' different task')
        value['prompt_sha256'] = sha256(value['prompt'].encode()).hexdigest()
        put(Path(child['root']) / 'job.json', value)
    elif change == 'parent-observation':
        value = deepcopy(r.observation); value['state'] = 'unknown'; put(r.observation_path, value)
    elif change == 'parent-gateway':
        put(p.gateway / 'call-01/intent.json', {'state': 'pending'})
    elif change == 'intent-child-hash':
        path = p.root / 'rejected-retry-intent.json'
        value = json.loads(path.read_text()); value['child_job_sha256'] = '0' * 64; put(path, value)
    elif change == 'baseline':
        r.baseline.write_bytes(r.baseline.read_bytes() + b' ')
    else:
        claim = next((p.store / 'openmaus-dispatch-claims').glob('*.json'))
        value = json.loads(claim.read_text()); value['root'] = str(p.root.parent / 'unrelated'); put(claim, value)
    with pytest.raises((ValueError, OSError)):
        dispatch.load_job(child['root'], p.base, p.store)


def test_no_alternate_root_or_store_bypasses_original_gap_claim(rejected):
    r, p = rejected, rejected.p
    child = prepare(r)
    with pytest.raises(dispatch.DispatchError, match='gap_already_claimed'):
        dispatch.prepare_job(p.task, p.base, p.store, p.root.parent / 'another-root')
    with pytest.raises(dispatch.DispatchError):
        prepare(r, store=p.root.parent / 'another-store')
    copied = dict(child, root=str(p.root.parent / 'copied-child'))
    put(Path(copied['root']) / 'job.json', copied)
    with pytest.raises(dispatch.DispatchError, match='binding_invalid'):
        dispatch.load_job(copied['root'], p.base, p.store)


def test_retry_intent_claim_survives_interrupted_child_creation_without_second_retry(rejected, monkeypatch):
    r, p = rejected, rejected.p
    original_new = dispatch._new
    def interrupted(path, value):
        if Path(path).name == 'job.json':
            assert (p.root / 'rejected-retry-intent.json').is_file()
            raise OSError('offline simulated child publication interruption')
        original_new(path, value)
    monkeypatch.setattr(dispatch, '_new', interrupted)
    with pytest.raises(OSError, match='interruption'):
        prepare(r)
    assert (p.root / 'rejected-retry-intent.json').is_file()
    with pytest.raises(dispatch.DispatchError, match='already_claimed'):
        prepare(r)
