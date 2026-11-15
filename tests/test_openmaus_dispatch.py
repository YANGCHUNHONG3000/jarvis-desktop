"""Offline gap/dispatch proof tests; synthetic tmp fixtures certify no native run."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import uuid

import pytest

from agent_service import adapter_development as development
from agent_service import local_skills, openmaus_dispatch as dispatch


INSTRUCTION = '请把 Word 唯一表格原样转成 Excel，不转换数字，不重新计算合计；然后生成 Word 报告，标题为“表格原文转存报告”。'
EFFECT = '保留 Word 表格全部行列和原始文本，生成 Excel 与注明未重算的 Word 报告；不转换数字、不保留原布局。'


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dispatch._bytes(value))


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    base, store, root = tmp_path / 'tasks', tmp_path / 'skills', tmp_path / 'job'
    task = (base / ('task-' + uuid.uuid4().hex)).resolve()
    task.mkdir(parents=True)
    (task / 'request.txt').write_text(INSTRUCTION, encoding='utf-8')
    gap = {'schema': 1, 'instruction_sha256': sha256(INSTRUCTION.encode()).hexdigest(),
           'model_reason': '适配器缺失', 'development_request':
           {'state': 'queued', 'automatic_code_execution': False}}
    put(task / 'capability-gap.json', gap)
    put(task / 'result.json', {'root': str(task), 'ok': False, 'kind': 'unsupported',
                             'state': 'unsupported', 'capability_gap': {
        'filename': 'capability-gap.json', 'sha256': sha256((task / 'capability-gap.json').read_bytes()).hexdigest()}})
    source = {'version': 1, 'task_root': str(task), 'workflow_root': str(tmp_path / 'workflow'),
              'step_id': 's1', 'artifact': str(tmp_path / 'selected.docx'),
              'sha256': 'a' * 64, 'receipt_sha256': 'b' * 64, 'token': 'c' * 64}
    monkeypatch.setattr(development, '_source_reference', lambda *_: deepcopy(source))
    monkeypatch.setattr(local_skills, 'implementation_sha256', lambda: 'd' * 64)
    job = dispatch.prepare_job(task, base, store, root)
    gateway = tmp_path / 'gateway-fixture'
    put(gateway / 'started.json', {'proof_kind': 'production', 'offline_fixture': True,
        'request_text_sha256': job['prompt_sha256'],
        'request_marker_sha256': sha256(('JARVIS_DEVELOPMENT_REQUEST:' + job['marker']).encode()).hexdigest()})
    from agent_service import budget
    ledger = budget.BudgetLedger(tmp_path / 'offline-budget.sqlite3')
    monkeypatch.setattr(budget, 'DEFAULT_LEDGER', ledger.path)
    runtime_root = tmp_path / 'runtime'
    put(runtime_root / 'runtime-manifest.json', {'offline_fixture': True})
    monkeypatch.setattr(dispatch.runtime, 'validate_runtime', lambda _: None)
    return SimpleNamespace(task=task, base=base, store=store, root=root, job=job,
                           source=source, runtime_root=runtime_root, gateway=gateway, ledger=ledger)


def candidate(job):
    return {'request_sha256': job['request_sha256'], 'manifest': {
        'schema': 1, 'id': job['candidate_id'], 'version': 1, 'name': '表格原文转存报告',
        'recipe': 'document_table_transcription', 'sum_columns': [], 'draft': False},
        'effect': EFFECT, 'test_plan': ['核验全部行列原始文字', '核验未重新计算及报告标题']}


class OfflineTransport:
    def __init__(self, prepared, value=None):
        self.spec = SimpleNamespace(root=prepared.runtime_root)
        self.root = prepared.runtime_root / 'mcp-fixture'
        self.root.mkdir(exist_ok=True)
        self.sequence = 0
        self.calls = []
        self.value = candidate(prepared.job) if value is None else value
        self.observation = {'targetId': 'offline-bot', 'taskId': 'offline-task',
                            'status': 'settled', 'state': 'completed',
                            'job': {'conversation': {'busy': False, 'queued': 0}}}

    def call(self, name, arguments, **kwargs):
        self.sequence += 1
        self.calls.append((name, deepcopy(arguments)))
        return deepcopy({
            'create_bot': {'bot': {'id': 'offline-bot'}},
            'create_task': {'task': {'taskId': 'offline-task'}},
            'send_bot_message': {'success': True, 'botId': 'offline-bot', 'taskId': 'offline-task'},
            'wait_for_conversation': self.observation,
            'get_bot_messages': {'taskId': 'offline-task', 'hasMore': False, 'messages': [
                {'role': 'bot', 'kind': 'text', 'text': json.dumps(self.value, ensure_ascii=False)}]},
        }[name])


def returned_fixture(prepared, value=None):
    """Synthetic proof shape in pytest tmp only, never claimed as production evidence."""
    client = OfflineTransport(prepared, value)
    dispatch.dispatch(prepared.job, client, gateway_root=prepared.gateway)
    assert dispatch.collect(prepared.job, client)['state'] == 'returned_for_review'
    gateway = prepared.gateway
    content = dispatch._bytes(client.value).decode()
    response = {'choices': [{'message': {'content': content}}]}
    put(gateway / 'call-01/response.json', response)
    request = {'model': 'jarvis-development', 'messages': [{'role': 'user', 'content': prepared.job['prompt']}],
               'stream': True}
    request_hash = sha256(dispatch._bytes(request)).hexdigest()
    put(gateway / 'call-01/intent.json', {'request': request, 'request_sha256': request_hash})
    usage = {'prompt_tokens': 12, 'completion_tokens': 3, 'total_tokens': 15}
    reservation = prepared.ledger.reserve(100, request_hash)
    prepared.ledger.settle(reservation, 50, usage)
    with sqlite3.connect(prepared.ledger.path) as db:
        db.row_factory = sqlite3.Row
        row = dict(db.execute('SELECT * FROM reservations WHERE id=?', (reservation,)).fetchone())
    put(gateway / 'call-01/result.json', {'proof_kind': 'production', 'state': 'completed',
        'request_sha256': request_hash, 'ledger_row': row,
        'last_call': {'reservation_id': reservation, 'state': 'settled', 'charged_micro': 50,
                     'provider': 'openai', 'model': 'offline-model', 'returned_model': 'offline-model', 'usage': usage},
        'offline_fixture': True, 'response_sha256': sha256((gateway / 'call-01/response.json').read_bytes()).hexdigest(),
        'cloud_result_sha256': sha256(dispatch._bytes(client.value)).hexdigest()})
    return gateway


def test_claim_reuses_original_job_and_cannot_change_root(prepared):
    p = prepared
    assert dispatch.prepare_job(p.task, p.base, p.store, p.root) == p.job
    with pytest.raises(dispatch.DispatchError, match='openmaus_gap_already_claimed'):
        dispatch.prepare_job(p.task, p.base, p.store, p.root.parent / 'different-root')
    assert not (p.root.parent / 'different-root').exists()


@pytest.mark.parametrize('mutation', ['source', 'instruction', 'implementation', 'job'])
def test_load_rejects_changed_pinned_inputs(prepared, monkeypatch, mutation):
    p = prepared
    if mutation == 'source':
        p.source['sha256'] = 'e' * 64
    elif mutation == 'instruction':
        (p.task / 'request.txt').write_text(INSTRUCTION + '另外一项操作', encoding='utf-8')
    elif mutation == 'implementation':
        monkeypatch.setattr(local_skills, 'implementation_sha256', lambda: 'e' * 64)
    else:
        altered = deepcopy(p.job)
        altered['prompt'] += '另外一项操作'
        put(p.root / 'job.json', altered)
    with pytest.raises((dispatch.DispatchError, development.DevelopmentError)):
        dispatch.load_job(p.root, p.base, p.store)


@pytest.mark.parametrize('mutation', ['source', 'instruction', 'implementation'])
def test_dispatch_rechecks_pinned_inputs_before_any_remote_call(prepared, monkeypatch, mutation):
    p, client = prepared, OfflineTransport(prepared)
    if mutation == 'source':
        p.source['sha256'] = 'e' * 64
    elif mutation == 'instruction':
        (p.task / 'request.txt').write_text(INSTRUCTION + '另外一项操作', encoding='utf-8')
    else:
        monkeypatch.setattr(local_skills, 'implementation_sha256', lambda: 'e' * 64)
    with pytest.raises((dispatch.DispatchError, development.DevelopmentError)):
        dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    assert not client.calls


def test_duplicate_dispatch_is_rejected_before_remote_calls(prepared):
    p, client = prepared, OfflineTransport(prepared)
    targets = dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    assert targets == {'bot_id': 'offline-bot', 'task_id': 'offline-task', 'send_id': p.job['marker']}
    initial_calls = list(client.calls)
    with pytest.raises(dispatch.DispatchError, match='already_claimed'):
        dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    assert client.calls == initial_calls


def test_collect_only_reads_original_task_and_preserves_dispatch_prefix(prepared):
    p, client = prepared, OfflineTransport(prepared)
    dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    prefix = {path: path.read_bytes() for path in p.root.glob('*.json')}
    client.calls.clear()
    assert dispatch.collect(p.job, client)['state'] == 'returned_for_review'
    assert [name for name, _ in client.calls] == ['wait_for_conversation', 'get_bot_messages']
    assert all(args.get('task_id') == 'offline-task' for _, args in client.calls)
    assert all(path.read_bytes() == raw for path, raw in prefix.items())


def test_reconnected_collect_uses_new_evidence_without_resending(prepared):
    p = prepared
    dispatch.dispatch(p.job, OfflineTransport(p), gateway_root=p.gateway)
    for _ in range(2):
        client = OfflineTransport(p)
        client.observation.update(status='timed-out', state='timed-out')
        assert dispatch.collect(p.job, client)['state'] == 'timed-out'
        assert [name for name, _ in client.calls] == ['wait_for_conversation']
    assert len(list(p.root.glob('observation-*.json'))) == 2


@pytest.mark.parametrize('status,state', [('settled', 'failed'), ('settled', 'cancelled'),
                                         ('running', 'completed'), ('settled', 'unknown')])
def test_settled_failed_and_noncompleted_never_return_candidate(prepared, status, state):
    p, client = prepared, OfflineTransport(prepared)
    dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    client.observation.update(status=status, state=state)
    client.calls.clear()
    assert dispatch.collect(p.job, client)['state'] == state
    assert [name for name, _ in client.calls] == ['wait_for_conversation']
    assert not (p.root / 'returned.json').exists()


@pytest.mark.parametrize('field', ['targetId', 'taskId'])
def test_collect_rejects_cross_task_identity(prepared, field):
    p, client = prepared, OfflineTransport(prepared)
    dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    client.observation[field] = 'another-task'
    with pytest.raises(dispatch.DispatchError, match='identity_changed'):
        dispatch.collect(p.job, client)
    assert not (p.root / 'returned.json').exists()


@pytest.mark.parametrize('mutation', ['recipe', 'wrong-source-recipe', 'extra-code', 'top-level-code',
                                     'wrong-id', 'wrong-request', 'test-plan'])
def test_untrusted_candidate_rejected_without_proposal(prepared, mutation):
    p, value = prepared, candidate(prepared.job)
    if mutation == 'recipe':
        value['manifest']['recipe'] = 'arbitrary_python'
    elif mutation == 'wrong-source-recipe':
        value['manifest']['recipe'] = 'table_copy'
    elif mutation == 'extra-code':
        value['manifest']['code'] = 'arbitrary code must never execute'
    elif mutation == 'top-level-code':
        value['code'] = 'arbitrary code must never execute'
    elif mutation == 'wrong-id':
        value['manifest']['id'] = 'another-candidate'
    elif mutation == 'wrong-request':
        value['request_sha256'] = '0' * 64
    else:
        value['test_plan'] = ['only one test']
    gateway = returned_fixture(p, value)
    with pytest.raises((dispatch.DispatchError, local_skills.SkillError, development.DevelopmentError)):
        dispatch.admit(p.root, p.base, p.store, gateway)
    assert not (p.root / 'admitted.json').exists()
    assert not list(p.store.glob('*/versions/*/manifest.json'))


def test_test_double_gateway_is_rejected(prepared):
    p, gateway = prepared, returned_fixture(prepared)
    start = json.loads((gateway / 'started.json').read_text())
    start['proof_kind'] = 'test_double'
    put(gateway / 'started.json', start)
    with pytest.raises(dispatch.DispatchError, match='gateway_binding_invalid'):
        dispatch.admit(p.root, p.base, p.store, gateway)
    assert not (p.root / 'admitted.json').exists()


@pytest.mark.parametrize('mutation', ['prompt-binding', 'response-bytes', 'cloud-hash', 'candidate-hash',
                                     'source', 'unknown', 'observation-failed'])
def test_admission_requires_matching_return_source_and_production_response(prepared, mutation):
    p, gateway = prepared, returned_fixture(prepared)
    if mutation == 'prompt-binding':
        start = json.loads((gateway / 'started.json').read_text())
        start['request_text_sha256'] = '0' * 64
        put(gateway / 'started.json', start)
    elif mutation == 'response-bytes':
        response = gateway / 'call-01/response.json'
        response.write_bytes(response.read_bytes() + b' ')
    elif mutation == 'cloud-hash':
        result = json.loads((gateway / 'call-01/result.json').read_text())
        result['cloud_result_sha256'] = '0' * 64
        put(gateway / 'call-01/result.json', result)
    elif mutation == 'candidate-hash':
        returned = json.loads((p.root / 'returned.json').read_text())
        returned['candidate']['effect'] += ' changed'
        put(p.root / 'returned.json', returned)
    elif mutation == 'source':
        p.source['artifact'] = str(p.root.parent / 'other-same-name.docx')
    elif mutation == 'unknown':
        put(gateway / 'call-01/unknown.json', {'state': 'unknown'})
    else:
        returned = json.loads((p.root / 'returned.json').read_text())
        observation = Path(returned['observation'])
        value = json.loads(observation.read_text())
        value['state'] = 'failed'
        put(observation, value)
        returned['observation_sha256'] = sha256(observation.read_bytes()).hexdigest()
        put(p.root / 'returned.json', returned)
    with pytest.raises(dispatch.DispatchError):
        dispatch.admit(p.root, p.base, p.store, gateway)
    assert not (p.root / 'admitted.json').exists()


@pytest.mark.parametrize('mutation', ['test-double-call', 'pending-call', 'unsettled-ledger',
                                     'wrong-charge', 'wrong-provider', 'wrong-model', 'missing-row',
                                     'copied-row-changed', 'intent-hash', 'intent-prompt'])
def test_admission_requires_exact_production_call_and_real_tmp_ledger_row(prepared, mutation):
    p, gateway = prepared, returned_fixture(prepared)
    path = gateway / 'call-01/result.json'
    result = json.loads(path.read_text())
    if mutation == 'test-double-call':
        result['proof_kind'] = 'test_double'
    elif mutation == 'pending-call':
        result['last_call']['state'] = 'pending'
    elif mutation == 'unsettled-ledger':
        pending = p.ledger.reserve(100, 'f' * 64)
        result['last_call']['reservation_id'] = pending
        with sqlite3.connect(p.ledger.path) as db:
            db.row_factory = sqlite3.Row
            result['ledger_row'] = dict(db.execute('SELECT * FROM reservations WHERE id=?', (pending,)).fetchone())
    elif mutation == 'wrong-charge':
        result['last_call']['charged_micro'] += 1
    elif mutation == 'wrong-provider':
        result['last_call']['provider'] = 'unapproved-provider'
    elif mutation == 'wrong-model':
        result['last_call']['returned_model'] = 'different-model'
    elif mutation == 'missing-row':
        result['last_call']['reservation_id'] = 'nonexistent-reservation'
    elif mutation == 'copied-row-changed':
        result['ledger_row']['request_hash'] = '0' * 64
    else:
        intent_path = gateway / 'call-01/intent.json'
        intent = json.loads(intent_path.read_text())
        if mutation == 'intent-hash':
            intent['request_sha256'] = '0' * 64
        else:
            intent['request']['messages'][-1]['content'] += ' another task'
            intent['request_sha256'] = sha256(dispatch._bytes(intent['request'])).hexdigest()
            result['request_sha256'] = intent['request_sha256']
        put(intent_path, intent)
    put(path, result)
    with pytest.raises(dispatch.DispatchError):
        dispatch.admit(p.root, p.base, p.store, gateway)
    assert not (p.root / 'admitted.json').exists()


def test_valid_offline_proof_imports_only_disabled_untested_proposal(prepared):
    p, gateway = prepared, returned_fixture(prepared)
    result = dispatch.admit(p.root, p.base, p.store, gateway)
    proposal = result['proposals'][0]
    assert proposal['actions'] == ['test']
    admitted = json.loads((p.root / 'admitted.json').read_text())
    assert admitted['tests_claimed'] is False and admitted['enabled'] is False
    assert result['versions'] == [admitted['proposal_digest']]
    assert not list(p.store.rglob('active.json'))


@pytest.mark.parametrize('mutation', ['source', 'instruction', 'implementation'])
def test_collect_rechecks_inputs_before_reading_remote_task(prepared, monkeypatch, mutation):
    p, client = prepared, OfflineTransport(prepared)
    dispatch.dispatch(p.job, client, gateway_root=p.gateway)
    client.calls.clear()
    if mutation == 'source':
        p.source['sha256'] = 'f' * 64
    elif mutation == 'instruction':
        (p.task / 'request.txt').write_text(INSTRUCTION + ' another instruction', encoding='utf-8')
    else:
        monkeypatch.setattr(local_skills, 'implementation_sha256', lambda: 'f' * 64)
    with pytest.raises((dispatch.DispatchError, development.DevelopmentError)):
        dispatch.collect(p.job, client)
    assert not client.calls



@pytest.mark.parametrize('role,kind', [('bot', 'digest'), ('bot', 'activity'), ('assistant', 'text'), ('user', 'text')])
def test_only_pinned_upstream_bot_text_is_candidate(prepared, role, kind):
    client = OfflineTransport(prepared)
    dispatch.dispatch(prepared.job, client, gateway_root=prepared.gateway)
    original_call = client.call
    def call(name, args, **kwargs):
        value = original_call(name, args, **kwargs)
        if name == 'get_bot_messages':
            value['messages'][0].update(role=role, kind=kind)
        return value
    client.call = call
    with pytest.raises(dispatch.DispatchError, match='openmaus_result_ambiguous'):
        dispatch.collect(prepared.job, client)
    assert not (Path(prepared.job['root']) / 'returned.json').exists()


def test_direct_api_idle_state_can_be_collected(prepared):
    client = OfflineTransport(prepared)
    client.observation['state'] = 'idle'
    dispatch.dispatch(prepared.job, client, gateway_root=prepared.gateway)
    assert dispatch.collect(prepared.job, client)['state'] == 'returned_for_review'


@pytest.mark.parametrize('conversation', [{}, {'busy': True, 'queued': 0}, {'busy': False, 'queued': 1}, {'busy': False, 'queued': False}])
def test_settled_with_unproven_quiet_state_is_not_collected(prepared, conversation):
    client = OfflineTransport(prepared)
    client.observation['job']['conversation'] = conversation
    dispatch.dispatch(prepared.job, client, gateway_root=prepared.gateway)
    dispatch.collect(prepared.job, client)
    assert not (Path(prepared.job['root']) / 'returned.json').exists()
    assert not any(name == 'get_bot_messages' for name, _ in client.calls)
