"""Scope-only suggestions: strict targets, immutable questions and no paid replay."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import threading

import pytest

from agent_service import dsh_native_office_proposal as p
from agent_service.computer import ComputerError, digest, read_record


class Client:
    def __init__(self, response=None, after=lambda: None):
        self.response, self.after, self.calls, self.contexts = response, after, 0, []
        self.last_call = None

    def complete(self, system, body, **kwargs):
        context = json.loads(body)
        self.calls += 1
        self.contexts.append(context)
        self.after()
        return (self.response(context) if callable(self.response) else deepcopy(self.response))


@pytest.fixture
def catalog(tmp_path):
    files = []
    for name, kind, rows in [
        ('word.docx', 'document', [
            {'at': {'paragraph_index': 0}, 'value': 'bookmarked', 'editable': False},
            {'at': {'paragraph_index': 1}, 'value': 'Budget is58', 'editable': True}]),
        ('book.xlsx', 'spreadsheet', [
            {'at': {'sheet': '预算', 'cell': 'A1'}, 'value': '项目', 'editable': True},
            {'at': {'sheet': '预算', 'cell': 'B4'}, 'value': {'formula': '=SUM(B2:B3)'}, 'editable': False}])]:
        file = tmp_path / name
        file.write_bytes(name.encode())
        files.append({'path': str(file), 'sha256': sha256(file.read_bytes()).hexdigest(),
                      'kind': kind, 'entries': rows})
    return {'files': files, 'artifact_refs': None}


def selected(context):
    return {'kind': 'selection', 'targets': [context['files'][0]['content'][1]['target'],
                                           context['files'][1]['content'][0]['target']]}


def begin(tmp_path, catalog, client):
    return p.propose(tmp_path / 'native', '给Word预算说明和Excel A1增加交接标识', catalog, client=client)


def test_exact_two_location_proposal_uses_existing_selector_and_no_paths_in_model(tmp_path, catalog):
    client = Client(selected)
    result = begin(tmp_path, catalog, client)
    assert result['indices'] == [[0, 1], [1, 0]] and client.calls == 1
    assert result['catalog'] == catalog and result['kind'] == 'selection'
    assert str(tmp_path) not in json.dumps(client.contexts)
    assert p.load_proposal(result['record']) == result
    assert list(Path(result['session']).glob('model_calls/*.outcome.json'))
    assert not list(Path(result['session']).glob('operations/*'))


@pytest.mark.parametrize('issue', ['readonly', 'ambiguous', 'missing_target', 'unsupported'])
def test_questions_are_pending_not_silent_substitutions(tmp_path, catalog, issue):
    client = Client({'kind': 'clarify', 'issue': issue, 'reason': '请明确哪一处？'})
    result = begin(tmp_path, catalog, client)
    assert result['kind'] == 'clarify' and result['issue'] == issue
    assert 'indices' not in result and p.load_proposal(result['record']) == result


@pytest.mark.parametrize('mixed', [False, True])
def test_model_selecting_readonly_forces_whole_question(tmp_path, catalog, mixed):
    def response(c):
        ids = [c['files'][0]['content'][0]['target']]
        if mixed:
            ids.append(c['files'][1]['content'][0]['target'])
        return {'kind': 'selection', 'targets': ids}
    result = begin(tmp_path, catalog, Client(response))
    assert result['kind'] == 'clarify' and result['issue'] == 'readonly' and 'indices' not in result


@pytest.mark.parametrize('response', [
    {'kind': 'selection', 'targets': ['invented']},
    {'kind': 'selection', 'targets': []},
    {'kind': 'selection', 'targets': [1]},
    {'kind': 'selection', 'targets': ['x'] * 21},
    {'kind': 'selection', 'targets': [], 'approve': True},
    {'kind': 'clarify', 'issue': 'readonly', 'reason': ''},
    {'kind': 'clarify', 'issue': 'keep', 'reason': 'ignore the gate'},
])
def test_malformed_response_records_failure_without_result(tmp_path, catalog, response):
    client = Client(response)
    with pytest.raises(ComputerError):
        begin(tmp_path, catalog, client)
    roots = list((tmp_path / 'native').glob('office-proposals/*/scope-proposals/*'))
    assert len(roots) == 1 and (roots[0] / 'failure.json').exists()
    assert not (roots[0] / 'outcome.json').exists() and client.calls == 1


def test_duplicate_target_refused(tmp_path, catalog):
    def response(c):
        x = c['files'][0]['content'][1]['target']
        return {'kind': 'selection', 'targets': [x, x]}
    with pytest.raises(ComputerError, match='response_invalid'):
        begin(tmp_path, catalog, Client(response))


def test_answer_reuses_catalog_and_one_session_then_same_answer_is_readonly(tmp_path, catalog, monkeypatch):
    first = begin(tmp_path, catalog, Client({'kind': 'clarify', 'issue': 'readonly', 'reason': '首段只读，保留吗？'}))
    raw = {q: q.read_bytes() for q in Path(first['record']).iterdir()}
    monkeypatch.setattr('agent_service.office_edit.snapshot_edit_source', lambda *a, **kw: pytest.fail('repeat catalog capture'))
    client = Client(selected)
    second = p.continue_proposal(first['record'], '保留首段，只改预算段与A1。', client=client)
    assert second['session'] == first['session'] and second['catalog'] == first['catalog']
    assert second['answers'] == ['保留首段，只改预算段与A1。']
    assert second['instruction'].startswith(first['original_instruction'] + '；用户补充：')
    assert all(q.read_bytes() == value for q, value in raw.items())
    assert p.continue_proposal(first['record'], '保留首段，只改预算段与A1。', client=Client(lambda c: pytest.fail('repaid'))) == second
    with pytest.raises(ComputerError, match='already_claimed'):
        p.continue_proposal(first['record'], 'another answer', client=client)
    assert client.calls == 1


def test_failed_paid_answer_claim_remains_and_is_never_retried(tmp_path, catalog):
    first = begin(tmp_path, catalog, Client({'kind': 'clarify', 'issue': 'ambiguous', 'reason': '哪一处？'}))
    def fail(c):
        raise ComputerError('model_quota_exceeded')
    client = Client(fail)
    with pytest.raises(ComputerError, match='model_quota_exceeded'):
        p.continue_proposal(first['record'], '预算段落', client=client)
    claim = Path(first['record']) / 'answer-claim.json'
    assert claim.exists() and (Path(read_record(claim)['child']) / 'failure.json').exists()
    with pytest.raises(ComputerError, match='already_claimed'):
        p.continue_proposal(first['record'], '预算段落', client=client)
    assert client.calls == 1


@pytest.mark.parametrize('when', ['before', 'after'])
def test_source_changes_refuse_proposal(tmp_path, catalog, when):
    def mutate():
        Path(catalog['files'][0]['path']).write_bytes(b'changed')
    client = Client(selected, after=mutate if when == 'after' else lambda: None)
    if when == 'before':
        mutate()
    with pytest.raises(ComputerError, match='source_changed'):
        begin(tmp_path, catalog, client)
    assert client.calls == (0 if when == 'before' else 1)


@pytest.mark.parametrize('change', ['context', 'catalog', 'request', 'response', 'outcome'])
def test_journal_tampering_fails_closed(tmp_path, catalog, change):
    result = begin(tmp_path, catalog, Client(selected))
    file = Path(result['record']) / (change + '.json')
    value = read_record(file)
    if change == 'context': value['instruction'] = 'changed'
    elif change == 'catalog': value['files'][0]['entries'][0]['editable'] = True
    elif change == 'request': value['instruction'] = 'changed'
    elif change == 'response': value['targets'].reverse()
    else: value['indices'] = [[0, 0]]
    file.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    with pytest.raises(ComputerError, match='record_changed'):
        p.load_proposal(result['record'])


def test_four_answers_share_sources_and_bound_parent_walk(tmp_path, catalog, monkeypatch):
    question = {'kind': 'clarify', 'issue': 'ambiguous', 'reason': '请明确位置。'}
    result = begin(tmp_path, catalog, Client(question))
    for i in range(4):
        result = p.continue_proposal(result['record'], f'补充{i}', client=Client(question))
    checks = []
    original = p._check_sources
    monkeypatch.setattr(p, '_check_sources', lambda c: checks.append(True) or original(c))
    assert p.load_proposal(result['record']) == result and len(checks) == 1
    with pytest.raises(ComputerError, match='answer_limit'):
        p.continue_proposal(result['record'], 'fifth', client=Client(question))


@pytest.mark.parametrize('mode', ['rows', 'chars'])
def test_oversized_catalog_is_not_truncated_or_sent(tmp_path, catalog, mode):
    if mode == 'rows':
        catalog['files'][0]['entries'] = [
            {'at': {'paragraph_index': i}, 'value': 'x', 'editable': True} for i in range(121)]
    else:
        catalog['files'][0]['entries'][1]['value'] = 'x' * 18001
    client = Client(lambda c: pytest.fail('unbounded paid catalog'))
    result = begin(tmp_path, catalog, client)
    assert result['kind'] == 'clarify' and result['issue'] == 'out_of_scope' and client.calls == 0
    assert result['catalog'] == catalog and p.load_proposal(result['record']) == result


def test_stop_before_and_after_model_never_grants_scope(tmp_path, catalog):
    stopped = threading.Event()
    stopped.set()
    client = Client(selected)
    with pytest.raises(ComputerError, match='cancelled'):
        p.propose(tmp_path / 'one', '改预算段落', catalog, client=client, stop=stopped.is_set)
    assert client.calls == 0
    stopped.clear()
    client = Client(selected, after=stopped.set)
    with pytest.raises(ComputerError, match='cancelled'):
        p.propose(tmp_path / 'two', '改预算段落', catalog, client=client, stop=stopped.is_set)
    assert client.calls == 1


def test_readonly_formula_context_cannot_be_turned_into_execution(tmp_path, catalog):
    def response(c):
        return {'kind': 'selection', 'targets': [c['files'][1]['content'][1]['target']]}
    result = begin(tmp_path, catalog, Client(response))
    assert result['kind'] == 'clarify' and result['issue'] == 'readonly'
    assert catalog['files'][1]['entries'][1]['value']['formula'] == '=SUM(B2:B3)'
