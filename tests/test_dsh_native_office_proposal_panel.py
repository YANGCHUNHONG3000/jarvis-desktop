"""No-window, no-network checks for optional Office range suggestion intake."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace, ModuleType
import sys
import threading

import pytest

from agent_service.dsh_native_office_proposal_panel import OfficeProposalControls


class Draft:
    def __init__(self):
        self.value = {'text': '修改预算', 'revision': 1}
    def unchanged(self, ticket):
        return self.value == ticket
    def snapshot(self):
        return deepcopy(self.value)
    def adopt(self, text):
        if text != self.value['text']:
            self.value = {'text': text, 'revision': self.value['revision'] + 1}
        return deepcopy(self.value)


@pytest.fixture
def controls(monkeypatch):
    panel = SimpleNamespace(closed=False, closing=False, stop_event=threading.Event(),
        pending_handoff=None, draft=Draft(), running=False, store=SimpleNamespace(base=Path('base')),
        status=SimpleNamespace(set=lambda text: messages.append(text)),
        scope_controls=SimpleNamespace(selection=lambda: deepcopy(choice)),
        on_busy=lambda busy: None, _controls=lambda: None, save=lambda: saved.append(True))
    messages, saved, choice, work = [], [], {'windows': [], 'sites': []}, []
    binding = ('source', (), 'completed')
    owner = SimpleNamespace(panel=panel, dialog=None, ticket=deepcopy(panel.draft.value),
                            binding=lambda: binding, current=lambda: panel.draft.unchanged(owner.ticket))
    panel.handoff = {'ticket': deepcopy(owner.ticket), 'source': binding, 'context': {'main_revision': 4}}
    panel._handoff_current = lambda h: h['context'] == {'main_revision': 4}
    result = OfficeProposalControls(owner)
    def reset():
        owner.ticket = None
        result.reset()
    owner.reset = reset
    owner.choose = lambda: work.append(('manual', None)) or True
    panel._work = lambda kind, fn: work.append((kind, fn)) or True
    result._dialog = lambda: work.append(('dialog', None))
    backend = ModuleType('agent_service.dsh_native_office_proposal')
    backend.reserve_proposal = lambda base: 'reserved-proposal-record'
    monkeypatch.setitem(sys.modules, backend.__name__, backend)
    result.capture()
    return result, panel, owner, choice, work, messages, saved, backend


def bundle():
    return {'record': 'proposal-record', 'instruction': '修改预算；用户补充：只改B2',
        'original_instruction': '修改预算', 'answers': ['只改B2'], 'kind': 'selection',
        'indices': [[0, 0]], 'catalog': {'files': [{'path': 'budget.xlsx', 'sha256': 'a' * 64,
            'kind': 'spreadsheet', 'entries': [
                {'at': {'sheet': '预算', 'cell': 'B2'}, 'value': 28, 'editable': True}]}],
            'artifact_refs': None}}


def deliver(c, b=None):
    c.show({'generation': c.generation, 'bundle': b or bundle()})


def test_success_adopts_answer_but_keeps_main_context(controls):
    c, p, owner, _, work, _, saved, _ = controls
    original_context = deepcopy(p.handoff['context'])
    deliver(c)
    assert p.draft.value['text'] == bundle()['instruction']
    assert owner.ticket == p.handoff['ticket'] == p.draft.value
    assert p.handoff['context'] == original_context and c.current()
    assert work == [('dialog', None)] and saved == [True]


def test_restart_state_is_only_pointer_and_original_handoff_context(controls):
    c, p, _, _, _, _, _, _ = controls
    deliver(c)
    state = c.state()
    assert state == {'schema': 1, 'record': 'proposal-record',
        'instruction': bundle()['instruction'], 'source_run': 'source', 'inputs': [],
        'source_kind': 'completed', 'handoff_context': {'main_revision': 4}}
    assert not {'catalog', 'indices', 'scope', 'windows'} & set(state)
    p.stop_event.set()
    assert c.state() == state  # A stop must not erase an uncertain paid attempt.


@pytest.mark.parametrize('field,value', [('instruction', None), ('inputs', ['other']),
    ('source_run', 'other'), ('source_kind', 'verified_partial'), ('record', None), ('extra', 1)])
def test_restart_state_refuses_changed_draft_or_source(controls, field, value):
    c, _, _, _, _, _, _, _ = controls
    deliver(c)
    state = c.state()
    state[field] = value
    with pytest.raises(ValueError, match='native_office_proposal_state_invalid'):
        c.load_state(state)


def test_restart_pointer_checks_record_then_adopts_only_verified_child(controls):
    c, p, owner, _, work, _, _, backend = controls
    deliver(c)
    state = c.state()
    old_context = deepcopy(p.handoff['context'])
    c.reset()
    c.load_state(state)
    assert c.restore_pending and c.bundle is None and c.current()
    seen = []
    child = {**bundle(), 'record': 'verified-child', 'instruction': bundle()['instruction'] + '；新补充'}
    backend.recover_proposal = lambda record: seen.append(record) or child
    backend.propose = lambda *a, **kw: pytest.fail('paid retry on restore')
    assert c.restore() and seen == []
    c.show(work[-1][1]())
    assert seen == ['proposal-record'] and c.bundle == child
    assert p.draft.value['text'] == child['instruction']
    assert p.handoff['context'] == old_context and owner.ticket == p.handoff['ticket']


def test_restore_failure_retains_pointer_for_readonly_recheck(controls):
    c, _, _, _, work, _, _, backend = controls
    deliver(c)
    state = c.state()
    c.failed()
    assert c.state() == state and c.restore_failed
    backend.recover_proposal = lambda record: bundle()
    backend.propose = lambda *a, **kw: pytest.fail('paid retry after failure')
    assert c.reopen() and work[-1][0] == 'office_proposal'
    assert work[-1][1]()['bundle'] == bundle()


def test_retire_restart_does_not_change_current_scope_or_bundle(controls):
    c, p, _, _, _, _, _, _ = controls
    deliver(c)
    p.office_scope = {'approved': 'only for current task'}
    c.retire_restart()
    assert c.state() is None and c.bundle == bundle() and c.current()
    assert p.office_scope == {'approved': 'only for current task'}


@pytest.mark.parametrize('change', ['draft', 'source', 'windows', 'handoff', 'pending', 'closed', 'closing', 'stop'])
def test_changed_context_never_adopts_late_proposal(controls, change):
    c, p, owner, choice, work, _, saved, _ = controls
    if change == 'draft': p.draft.adopt('新任务')
    elif change == 'source': owner.binding = lambda: ('new', (), 'completed'); owner.current = lambda: False
    elif change == 'windows': choice['windows'] = [42]
    elif change == 'handoff': p.handoff['context'] = {'main_revision': 5}
    elif change == 'pending': p.pending_handoff = {'new': True}
    elif change == 'closed': p.closed = True
    elif change == 'closing': p.closing = True
    else: p.stop_event.set()
    before = deepcopy(p.draft.value)
    deliver(c)
    assert p.draft.value == before and not saved and not work


def test_old_generation_does_not_discard_new_proposal(controls):
    c, p, owner, _, work, _, _, _ = controls
    old = c.generation
    c.capture()
    c.show({'generation': old, 'bundle': bundle()})
    assert c.requested and c.generation != old and not work


def test_start_runs_only_on_worker_and_uses_supplied_catalog(controls):
    c, p, owner, _, work, _, _, backend = controls
    seen = []
    backend.propose = lambda base, instruction, catalog, **kw: seen.append((base, instruction, catalog)) or bundle()
    catalog = bundle()['catalog']
    p.running = True
    assert c.start(catalog)
    assert not seen and work[0][0] == 'office_proposal'
    response = work[0][1]()
    assert seen == [(p.store.base, '修改预算', catalog)]
    assert response['generation'] == c.generation


def test_first_attempt_saves_reserved_pointer_before_starting_model_worker(controls):
    c, p, _, _, work, _, _, backend = controls
    saved = []
    p.save = lambda: saved.append(c.state()) or True
    backend.propose = lambda *a, **kw: bundle()
    assert c.start(bundle()['catalog'])
    assert saved[0]['record'] == 'reserved-proposal-record'
    assert saved[0]['instruction'] == '修改预算' and work[-1][0] == 'office_proposal'


def test_reserved_pointer_save_failure_never_calls_model_or_starts_worker(controls):
    c, p, _, _, work, _, _, backend = controls
    p.save = lambda: False
    backend.propose = lambda *a, **kw: pytest.fail('paid call after pointer save failure')
    assert not c.start(bundle()['catalog']) and not work


def test_clarification_and_selection_share_answer_path_without_catalog_read(controls):
    c, _, _, _, work, _, _, backend = controls
    b = bundle()
    b.update(kind='clarify', issue='unsupported', reason='该段只读，请指定可编辑位置')
    b.pop('indices')
    deliver(c, b)
    seen = []
    backend.continue_proposal = lambda record, answer, **kw: seen.append((record, answer)) or bundle()
    assert c.answer('只改预算B2')
    assert not seen
    assert work[-1][0] == 'office_proposal'
    work[-1][1]()
    assert seen == [('proposal-record', '只改预算B2')]


def test_confirm_reloads_evidence_and_uses_original_approval(controls, monkeypatch):
    from agent_service import dsh_native_office_panel
    c, _, _, _, work, _, _, backend = controls
    deliver(c)
    backend.load_proposal = lambda record: bundle()
    seen = []
    monkeypatch.setattr(dsh_native_office_panel, 'approve_selection',
        lambda task, catalog, chosen: seen.append((task, catalog, chosen)) or {'approved': True})
    assert c.confirm() and not seen
    assert work[-1][1]() == {'approved': True}
    assert seen[0][2]['scope'][0]['locations'] == [{'sheet': '预算', 'cell': 'B2'}]


def test_confirm_changed_record_refuses_before_approval(controls):
    c, _, _, _, work, _, _, backend = controls
    deliver(c)
    backend.load_proposal = lambda record: {**bundle(), 'instruction': 'changed'}
    assert c.confirm()
    with pytest.raises(ValueError, match='native_office_proposal_changed'):
        work[-1][1]()


def test_empty_answer_does_not_close_or_call_worker(controls):
    c, _, _, _, work, _, _, _ = controls
    deliver(c)
    before = list(work)
    assert not c.answer('  ') and work == before and c.requested


def test_manual_fallback_is_explicit_and_resets_proposal(controls):
    c, _, _, _, work, _, _, _ = controls
    deliver(c)
    assert c.manual()
    assert not c.requested and work[-1] == ('manual', None)


def test_reopen_reuses_record_without_another_catalog_or_model(controls):
    c, _, _, _, work, _, _, backend = controls
    deliver(c)
    seen = []
    backend.load_proposal = lambda record: seen.append(record) or bundle()
    backend.propose = lambda *a, **kw: pytest.fail('unexpected paid call')
    assert c.reopen() and not seen
    deliver_result = work[-1][1]()
    c.show(deliver_result)
    assert seen == ['proposal-record'] and c.current()


def test_user_cancel_revokes_scope_but_retains_current_paid_suggestion(controls):
    c, p, _, _, work, _, _, backend = controls
    deliver(c)
    p.office_scope = {'previously': 'authorized'}
    c.cancel()
    assert p.office_scope is None and c.bundle == bundle() and c.current()
    seen = []
    backend.load_proposal = lambda record: seen.append(record) or bundle()
    backend.propose = lambda *a, **kw: pytest.fail('repeat paid call after user close')
    assert c.reopen()
    c.show(work[-1][1]())
    assert seen == ['proposal-record'] and p.office_scope is None


@pytest.mark.parametrize('change', ['draft', 'windows', 'reset'])
def test_cancel_does_not_preserve_invalid_suggestion(controls, change):
    c, p, owner, choice, _, _, _, _ = controls
    deliver(c)
    if change == 'draft': p.draft.adopt('new draft')
    elif change == 'windows': choice['windows'] = [17]
    else: owner.reset()
    c.cancel()
    assert not c.requested and c.bundle is None and not c.reopen()


@pytest.mark.parametrize('change', ['draft', 'windows', 'handoff'])
def test_stop_does_not_preserve_suggestion_when_input_context_really_changed(controls, change):
    c, p, _, choice, _, _, _, _ = controls
    deliver(c)
    if change == 'draft': p.draft.adopt('用户的新任务')
    elif change == 'windows': choice['windows'] = [42]
    elif change == 'handoff': p.handoff['context'] = {'main_revision': 8}
    p.closing = True
    p.stop_event.set()
    deliver(c)
    assert not c.requested and c.restart_record is None and c.bundle is None


@pytest.mark.parametrize('change', ['stop', 'closing', 'callback', 'pending'])
@pytest.mark.parametrize('action', ['show', 'cancel', 'answer', 'confirm', 'manual'])
def test_deferred_main_or_stop_never_discards_same_native_paid_pointer(controls, change, action):
    c, p, _, _, work, _, _, _ = controls
    deliver(c)
    original_state, original_draft = c.state(), deepcopy(p.draft.value)
    if change == 'stop': p.stop_event.set()
    elif change == 'closing': p.closing = True
    elif change == 'callback': p._handoff_current = lambda handoff: False
    else: p.pending_handoff = {'new': True}
    work.clear()
    if action == 'show': deliver(c)
    elif action == 'answer': c.answer('尚未采用的新答复')
    else: getattr(c, action)()
    assert c.state() == original_state and c.restore_failed and c.requested
    assert p.draft.value == original_draft and not work
