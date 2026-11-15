"""Immutable clarification recovery; all clients and native effects are offline."""
from copy import deepcopy
import json

import pytest

from agent_service import mixed_tasks as mixed, windows_task as task
from agent_service.computer import ComputerError, digest
from test_mixed_tasks import (Client, RejectionClient, STEPS, WINDOW, setup, office_setup,
                              rejected_office, windows_plan)


def reject_split(root, kind='clarify'):
    client = Client({kind: 'Which cell should change?'})
    with pytest.raises(ComputerError, match='mixed_split_unsupported'):
        mixed.split(root, client)
    view = mixed.inspect(root)
    assert view['state'] == 'split_clarification' and client.calls == 1
    return view, client


def rewrite(path, value):
    """Change the payload and its envelope hash, exercising semantic bindings."""
    path.write_text(json.dumps({'schema': 1, 'payload': value, 'sha256': digest(value)}), encoding='utf-8')


def snapshot(root):
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in root.rglob('*') if path.is_file()
            and path.name != 'task.lease'}


@pytest.mark.parametrize('kind', ['clarify', 'unsupported'])
def test_explicit_split_answer_preserves_full_request_and_independent_approval(setup, kind):
    root, records = setup
    old_view, client = reject_split(root, kind)
    old = snapshot(root)
    assert mixed.inspect(root) == old_view
    with pytest.raises(ComputerError, match='pending_no_retry'):
        mixed.split(root, client)
    revised = mixed.answer(root, 'Only Excel A1; then select Documents.')
    assert revised['state'] == 'split_required' and revised['records'] == records
    assert revised['initial_records'] == records and revised['initial_records'] is not revised['records']
    assert revised['instruction'] == old_view['instruction'] + ' 补充说明：Only Excel A1; then select Documents.'
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert client.calls == 1
    response_client = Client()
    reviewed = mixed.split(root, response_client)
    assert reviewed['state'] == 'review' and response_client.calls == 1
    intent = mixed._load(root/'split-revision-1-intent.json')
    assert intent['context']['instruction'] == revised['instruction']
    with pytest.raises(ComputerError, match='prepare_unavailable'):
        mixed.prepare(root, response_client)
    with pytest.raises(ComputerError, match='approval_required'):
        mixed.approve(root, None)
    assert mixed.approve(root, reviewed['plan_sha256'])['state'] == 'ready'
    assert mixed.split(root, response_client)['state'] == 'ready' and response_client.calls == 1
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())


@pytest.mark.parametrize('response', [None, {}, {'clarify': ''}, {'clarify': 'why', 'steps': STEPS},
                                    {'unsupported': 4}, {'clarify': 'x'*301}, {'steps': STEPS[:1]}])
@pytest.mark.parametrize('revised', [False, True])
def test_unknown_or_bad_split_response_never_allows_answer_or_paid_retry(setup, response, revised):
    root, _ = setup
    if revised:
        reject_split(root)
        mixed.answer(root, 'A1')
    client = Client(response if response is not None else {}, error=response is None)
    with pytest.raises((ComputerError, RuntimeError)):
        mixed.split(root, client)
    assert mixed.inspect(root)['state'] == 'split_pending'
    old = snapshot(root)
    with pytest.raises(ComputerError, match='answer_unavailable'):
        mixed.answer(root, 'A1')
    with pytest.raises(ComputerError, match='pending_no_retry'):
        mixed.split(root, client)
    assert client.calls == 1 and snapshot(root) == old


def test_split_revisions_are_bounded_to_four_and_keep_every_exact_answer(setup):
    root, _ = setup
    original = mixed.inspect(root)['instruction']
    for n in range(5):
        view, _ = reject_split(root)
        assert view['clarification']['revision_count'] == n
        if n < 4:
            old = snapshot(root)
            original += f' 补充说明：Answer {n}'
            assert mixed.answer(root, f'Answer {n}')['instruction'] == original
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    old = snapshot(root)
    with pytest.raises(ComputerError, match='split_revision_limit'):
        mixed.answer(root, 'fifth answer')
    assert snapshot(root) == old


@pytest.mark.parametrize('answer', ['', ' padded', 'x'*4000, 'bad\0answer', None])
def test_split_answer_length_and_content_are_checked_before_writing(setup, answer):
    root, _ = setup
    reject_split(root)
    old = snapshot(root)
    with pytest.raises(ComputerError, match='answer_invalid'):
        mixed.answer(root, answer)
    assert snapshot(root) == old


@pytest.mark.parametrize('effect', ['approval.json', 'split.json', 'step-0-intent.json',
                                  'step-0-dispatch-unknown.json', 'step-2-complete.json'])
def test_split_answer_cannot_follow_approval_plan_or_any_child_effect(setup, effect):
    root, _ = setup
    reject_split(root)
    mixed._save(root/effect, {'untrusted': True})
    with pytest.raises(ComputerError):
        mixed.answer(root, 'A1')
    assert not (root/'split-revision-1.json').exists()


@pytest.mark.parametrize('target', ['intent', 'response', 'answer', 'previous', 'instruction',
                                  'sources', 'rejection', 'manifest', 'missing_response'])
def test_old_split_request_response_and_revision_bindings_are_rechecked_after_success(setup, target):
    root, _ = setup
    reject_split(root)
    mixed.answer(root, 'A1')
    mixed.split(root, Client())
    if target in {'intent', 'response'}:
        path = root/('split-'+target+'.json')
        value = mixed._load(path)
        if target == 'intent':
            value['context']['instruction'] += ' changed'
        else:
            value['clarify'] = 'Changed reason'
        rewrite(path, value)
    elif target == 'missing_response':
        # This file is a disposable test fixture, not a user record.
        (root/'split-response.json').unlink()
    else:
        path = root/'split-revision-1.json'
        value = mixed._load(path)
        key = {'answer': 'answer', 'previous': 'previous_sha256', 'instruction': 'instruction',
               'sources': 'source_ids', 'rejection': 'rejection', 'manifest': 'manifest_sha256'}[target]
        value[key] = [] if key == 'source_ids' else 'tampered'
        rewrite(path, value)
    client = Client()
    for operation in [lambda: mixed.inspect(root), lambda: mixed.split(root, client),
                      lambda: mixed.answer(root, 'Try again')]:
        with pytest.raises(ComputerError):
            operation()
    assert client.calls == 0


@pytest.mark.parametrize('name', ['split-response.json', 'split-revision-1-response.json',
                                'split-revision-2.json', 'split-revision-5.json',
                                'split-revision-1-effect.txt'])
def test_orphan_or_noncontiguous_split_records_block_new_paid_request(setup, name):
    root, _ = setup
    mixed._save(root/name, {'clarify': 'orphan'})
    client = Client()
    with pytest.raises(ComputerError):
        mixed.split(root, client)
    assert client.calls == 0 and not (root/'split-intent.json').exists()


def test_split_source_selection_can_only_shrink_and_plan_cannot_widen(office_setup):
    old_root, records = office_setup
    config = mixed._config(old_root)[1]
    root = mixed.create('Edit Excel then select Documents', records, [WINDOW],
                        parent=old_root.parent, task_base=config['task_base'])
    reject_split(root)
    with pytest.raises(ComputerError, match='revision_invalid'):
        mixed.answer(root, 'A1', ['s3'])
    mixed.answer(root, 'Only first workbook A1', ['s1'])
    reject_split(root)
    with pytest.raises(ComputerError, match='revision_invalid'):
        mixed.answer(root, 'also the second', ['s2'])
    mixed.answer(root, 'A1 to 3')
    client = Client({'steps': [STEPS[0], {**STEPS[1], 'source_ids': ['s2']}]})
    with pytest.raises(ComputerError, match='identifier_invalid'):
        mixed.split(root, client)
    assert mixed.inspect(root)['state'] == 'split_pending'
    context = mixed._load(root/'split-revision-2-intent.json')['context']
    assert [source['id'] for source in context['sources']] == ['s1']


def test_old_schema_split_without_revisions_still_restores(setup):
    root, _ = setup
    view = mixed.split(root, Client())
    assert set(mixed._load(root/'split.json')) == {'manifest_sha256', 'steps'}
    assert mixed.inspect(root) == view
    assert mixed.approve(root, view['plan_sha256'])['state'] == 'ready'


def test_child_answer_appends_to_original_step_and_preserves_source_subset(rejected_office):
    root, _, client, before = rejected_office
    old = snapshot(root)
    view = mixed.answer(root, 'Use the first workbook only.', ['s1'])
    assert view['state'] == 'ready' and view['steps'] == before['steps']
    assert view['current_step']['instruction'] == before['current_step']['instruction'] + ' 补充说明：Use the first workbook only.'
    assert view['current_step']['source_ids'] == ['s1'] and client.calls == 1
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    revision = mixed._load(root/'step-0-revision-1.json')
    assert revision['answer'] == 'Use the first workbook only.'
    revision['answer'] = 'different answer'
    rewrite(root/'step-0-revision-1.json', revision)
    with pytest.raises(ComputerError):
        mixed.inspect(root)


@pytest.mark.parametrize('answer', ['x'*1000, 'First line\nSecond line', 'tab\there', 'control\x7f'])
def test_child_answer_bound_is_applied_to_whole_subinstruction(rejected_office, answer):
    root, _, _, _ = rejected_office
    with pytest.raises(ComputerError, match='answer_invalid'):
        mixed.answer(root, answer)
    assert not (root/'step-0-revision-1.json').exists()


def test_child_answer_default_source_selection_and_four_revision_limit(rejected_office):
    root, _, _, initial = rejected_office
    expected = initial['current_step']['instruction']
    for n in range(4):
        expected += f' 补充说明：A1 to {n+4}'
        view = mixed.answer(root, f'A1 to {n+4}')
        assert view['current_step']['instruction'] == expected
        assert view['current_step']['source_ids'] == initial['clarification']['source_ids']
        assert mixed.prepare(root, RejectionClient())['state'] == 'clarification'
    with pytest.raises(ComputerError, match='revision_limit'):
        mixed.answer(root, 'A1 to 9')


@pytest.mark.parametrize('target', ['request_prefix', 'revision_sha256', 'current_response', 'missing_intent'])
def test_successful_revised_split_binds_exact_final_request(setup, target):
    root, _ = setup
    reject_split(root)
    mixed.answer(root, 'A1')
    mixed.split(root, Client())
    if target in {'request_prefix', 'revision_sha256'}:
        value = mixed._load(root/'split.json')
        value[target] = 'wrong'
        rewrite(root/'split.json', value)
    elif target == 'current_response':
        rewrite(root/'split-revision-1-response.json', {'clarify': 'changed'})
    else:
        (root/'split-revision-1-intent.json').unlink()
    with pytest.raises(ComputerError):
        mixed.inspect(root)


def test_completed_windows_prefix_is_immutable_and_restart_prepares_only_answered_office(
        office_setup, monkeypatch):
    old_root, records = office_setup
    config = mixed._config(old_root)[1]
    root = mixed.create('Select Documents then edit Excel', records, [WINDOW],
                        parent=old_root.parent, task_base=config['task_base'])
    root, planned, backend = windows_plan((root, records), monkeypatch)
    mixed.execute(root, planned['current']['plan_sha256'])
    rejected = mixed.prepare(root, RejectionClient('clarify'))
    assert rejected['current_index'] == 1 and rejected['state'] == 'clarification'
    old = snapshot(root)
    result = mixed.answer(root, 'A1 to 4')
    assert result['current_index'] == 1 and result['state'] == 'ready'
    assert mixed.inspect(root) == result
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    class EditClient:
        calls = 0
        def complete(self, system, context, **kwargs):
            self.calls += 1
            data = json.loads(context)
            assert data['instruction'] == result['current_step']['instruction']
            target = next(item['target'] for item in data['files'][0]['content'] if item.get('editable'))
            return {'kind': 'edits', 'changes': [{'target': target, 'after': 4}]}
    client = EditClient()
    preview = mixed.prepare(root, client)
    assert preview['current_index'] == 1 and preview['state'] == 'preview'
    assert len(backend.calls) == 1 and client.calls == 1
    assert (root/'step-1-revision-1-plan.json').exists()
    assert mixed.inspect(root) == preview
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())


def test_answer_is_unavailable_for_fresh_or_successful_split(setup):
    root, _ = setup
    with pytest.raises(ComputerError, match='answer_unavailable'):
        mixed.answer(root, 'A1')
    mixed.split(root, Client())
    with pytest.raises(ComputerError, match='answer_unavailable'):
        mixed.answer(root, 'A1')
