from copy import deepcopy
import pytest

from agent_service import office_action_edit_handoff as handoff


@pytest.fixture
def setup(monkeypatch):
    from agent_service import office_action_batch, office_handoff, workspace_state
    records = [{'path': 'C:/verified.xlsx', 'sha256': 'a' * 64},
               {'path': 'C:/verified.docx', 'sha256': 'b' * 64}]
    refs = [{'kind': 'office_action', 'artifact': r['path'], 'sha256': r['sha256']} for r in records]
    calls = []
    monkeypatch.setattr(office_action_batch, 'inspect', lambda *a: {
        'state': 'complete', 'outputs': [dict(id=f's{i}', **r) for i, r in enumerate(records)]})
    def select(items, **kwargs):
        calls.append((deepcopy(items), kwargs))
        return deepcopy(refs)
    monkeypatch.setattr(office_handoff, 'select_outputs', select)
    monkeypatch.setattr(workspace_state, 'verify', lambda payload, base: {
        'payload': payload, 'refs': deepcopy(refs), 'source_ref': None})
    context = {'payload': {'draft': '', 'records': [], 'source': None}, 'revision': 7, 'unavailable': False}
    return context, records, refs, calls


def test_delivery_registers_exact_batch_and_preserves_new_main_draft(setup):
    context, records, refs, calls = setup
    context['payload']['draft'] = 'new main draft'
    result = handoff.prepare('completed-batch', context, 'panel draft', 'old instruction', task_base='tasks')
    assert result['edit_delivery']['payload'] == {'draft': 'new main draft', 'records': records, 'source': None}
    assert result['edit_delivery']['refs'] == refs
    assert calls == [(records, {'base': 'tasks', 'action_batch': 'completed-batch'})]


@pytest.mark.parametrize(('draft', 'submitted', 'expected'), [
    ('fresh instruction', 'finished instruction', 'fresh instruction'),
    ('finished instruction', 'finished instruction', ''),
    ('finished instruction\n', 'finished instruction', ''),
])
def test_only_unsent_panel_instruction_is_carried(setup, draft, submitted, expected):
    result = handoff.prepare('batch', setup[0], draft, submitted, task_base='tasks')
    assert result['edit_delivery']['payload']['draft'] == expected


@pytest.mark.parametrize('field', ['workspace', 'panel'])
def test_async_draft_race_never_overwrites(setup, field):
    context = setup[0]
    result = handoff.prepare('batch', context, 'draft', None, task_base='tasks')
    current = deepcopy(context)
    instruction = 'draft'
    if field == 'workspace': current['revision'] += 1
    else: instruction = 'newly typed draft'
    applied = []
    assert handoff.adopt(result, current, instruction, lambda value: applied.append(value)) is False
    assert applied == []


def test_adopt_uses_verified_payload_without_executing_or_planning(setup):
    result = handoff.prepare('batch', setup[0], 'draft', None, task_base='tasks')
    applied = []
    def apply(value): applied.append(value); return True
    assert handoff.adopt(result, setup[0], 'draft', apply)
    assert applied == [result['edit_delivery']]


def test_incomplete_batch_cannot_register(setup, monkeypatch):
    from agent_service import office_action_batch
    monkeypatch.setattr(office_action_batch, 'inspect', lambda *a: {'state': 'paused'})
    with pytest.raises(ValueError, match='incomplete'):
        handoff.prepare('batch', setup[0], 'draft', None, task_base='tasks')
    assert setup[3] == []


def test_reverification_reference_mismatch_stops_delivery(setup, monkeypatch):
    from agent_service import workspace_state
    monkeypatch.setattr(workspace_state, 'verify', lambda *a: {'refs': []})
    with pytest.raises(ValueError, match='reference_changed'):
        handoff.prepare('batch', setup[0], 'draft', None, task_base='tasks')


def test_unavailable_workspace_does_not_register(setup):
    setup[0]['unavailable'] = True
    with pytest.raises(ValueError, match='workspace_unavailable'):
        handoff.prepare('batch', setup[0], 'draft', None, task_base='tasks')
    assert setup[3] == []


def test_same_live_submitted_main_is_cleared_but_panel_new_draft_survives(setup):
    context = setup[0]
    context.update(draft_owner='same-process')
    context['payload']['draft'] = 'finished'
    result = handoff.prepare('batch', context, 'new panel instruction', 'finished', task_base='tasks', submitted_workspace=deepcopy(context))
    assert result['edit_delivery']['payload']['draft'] == 'new panel instruction'


@pytest.mark.parametrize('changed', ['revision', 'draft_owner'])
def test_retyped_same_text_or_restart_cannot_clear_main_draft(setup, changed):
    context = setup[0]
    context.update(draft_owner='original-process')
    context['payload']['draft'] = 'finished'
    submitted = deepcopy(context)
    context[changed] = 9 if changed == 'revision' else 'new-process'
    result = handoff.prepare('batch', context, 'new panel draft', 'finished', task_base='tasks', submitted_workspace=submitted)
    assert result['edit_delivery']['payload']['draft'] == 'finished'


def test_panel_changed_and_changed_back_during_verification_does_not_adopt(setup):
    ticket = {'revision': 2, 'text': 'draft'}
    result = handoff.prepare('batch', setup[0], 'draft', None, task_base='tasks', panel_ticket=ticket)
    applied = []
    assert not handoff.adopt(result, setup[0], 'draft', lambda value: applied.append(value),
                             panel_ticket={'revision': 4, 'text': 'draft'})
    assert applied == []


def test_action_word_is_not_misclassified_as_original_mail(monkeypatch):
    from agent_service import daily_task_routing
    def forbidden(*args): raise AssertionError('action source has no original mail task_root')
    monkeypatch.setattr(daily_task_routing, 'read_record', forbidden)
    refs = [{'kind': 'office_action', 'artifact': 'C:/native-output.docx', 'sha256': 'a' * 64},
            {'kind': 'office_action', 'artifact': 'C:/native-output.xlsx', 'sha256': 'b' * 64}]
    assert daily_task_routing._mail_exports(refs, 'unused') == [False, False]
