"""Parent contract tests; no GUI, paid calls or native Office execution."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from agent_service import mixed_tasks as mixed, windows_task as task
from agent_service.computer import ComputerError, digest, read_record
from agent_service.windows_auto import PROVIDER_BINDING
from test_windows_task import WINDOW, Backend, condition, control, goal


STEPS = [
    {'kind': 'windows', 'instruction': 'Select Documents', 'source_ids': [], 'window_ids': ['w1']},
    {'kind': 'office_edit', 'instruction': 'Set A1 to 3', 'source_ids': ['s1'], 'window_ids': []},
]


class Client:
    def __init__(self, response=None, error=False):
        self.response = {'steps': deepcopy(STEPS)} if response is None else response
        self.calls = 0
        self.error = error

    def complete(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise RuntimeError('simulated interrupted call')
        return deepcopy(self.response)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(mixed, 'ROOT', tmp_path)
    source = tmp_path / 'old-success.xlsx'
    source.write_bytes(b'preserved-successful-artifact')
    records = [{'path': str(source), 'sha256': sha256(source.read_bytes()).hexdigest()}]
    def refs(rows, *, base):
        for row in rows:
            if sha256(Path(row['path']).read_bytes()).hexdigest() != row['sha256']:
                raise ComputerError('changed_source')
        return [{'artifact': row['path'], 'sha256': row['sha256'], 'receipt_sha256': 'a'*64} for row in rows]
    monkeypatch.setattr(mixed, 'select_outputs', refs)
    root = mixed.create('先选择Documents，然后把Excel A1改成3', records, [WINDOW],
                        parent=tmp_path/'mixed', task_base=tmp_path)
    return root, records


def ready(setup):
    root, _ = setup
    view = mixed.split(root, Client())
    return root, mixed.approve(root, view['plan_sha256'])


def windows_plan(setup, monkeypatch, *, conditions=None):
    from agent_service import windows_access, windows_intent, windows_auto
    root, _ = ready(setup)
    backend = Backend(control(bounds=[10, 10, 90, 35]), control('Downloads', bounds=[10, 40, 90, 65]))
    backend.provider_binding = deepcopy(PROVIDER_BINDING)
    backend.allowed = windows_access.AutoWindowsBackend.allowed
    observe = backend.observe
    def complete_observation(window, *, stop):
        return {**observe(window, stop=stop), 'scope': 'visible_controls', 'application': 'explorer'}
    backend.observe = complete_observation
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    monkeypatch.setattr(windows_access, 'backend_for_binding', lambda binding: backend)
    # This fixture exercises the parent and real task journal, not a native auto
    # worker receipt; that verifier has its own provider integration coverage.
    monkeypatch.setattr(windows_auto, 'verify_result', lambda *args: None)
    planned = goal(*(conditions or [condition()]))
    planned['instruction'] = STEPS[0]['instruction']
    class GoalClient:
        def complete(self, system, context, **kwargs):
            candidates = json.loads(context)['windows'][0]['candidates']
            return {'conditions': [{'id': next(row['id'] for row in candidates
                    if row['label'] == condition['selector']['name']),
                    'state': condition['state'], 'value': condition['value'], 'retain': condition['retain']}
                    for condition in planned['conditions']]}
    view = mixed.prepare(root, GoalClient())
    return root, view, backend


def test_split_claim_and_complete_response_are_reused(setup):
    root, records = setup
    assert mixed.inspect(root)['state'] == 'split_required'
    client = Client()
    view = mixed.split(root, client)
    assert view['state'] == 'review' and view['records'] == records
    assert mixed.split(root, client) == view and client.calls == 1
    intent = mixed._load(root/'split-intent.json')
    assert intent['context']['sources'][0]['id'] == 's1'
    assert 'path' not in intent['context']['sources'][0]


def test_missing_split_response_never_calls_again(setup):
    root, _ = setup
    client = Client(error=True)
    with pytest.raises(RuntimeError):
        mixed.split(root, client)
    assert mixed.inspect(root)['state'] == 'split_pending'
    with pytest.raises(ComputerError, match='mixed_split_pending_no_retry'):
        mixed.split(root, client)
    assert client.calls == 1


@pytest.mark.parametrize('response', [
    {'steps': STEPS[:1]}, {'steps': STEPS*3}, {'steps': [STEPS[0], STEPS[0]]},
    {'steps': [{**STEPS[0], 'window_ids': ['w9']}, STEPS[1]]},
    {'steps': [STEPS[0], {**STEPS[1], 'source_ids': ['s2']}]},
    {'steps': [STEPS[0], {**STEPS[1], 'path': 'C:/invented.xlsx'}]},
    {'steps': [STEPS[0], {**STEPS[1], 'window_ids': ['w1']}]},
    {'unsupported': 'cannot preserve the complete instruction'},
])
def test_invalid_or_incomplete_split_is_not_approved_or_retried(setup, response):
    root, _ = setup
    client = Client(response)
    with pytest.raises(ComputerError):
        mixed.split(root, client)
    assert not (root/'split.json').exists()
    with pytest.raises(ComputerError, match='pending_no_retry'):
        mixed.split(root, client)
    assert client.calls == 1


def test_split_approval_and_sources_are_exact(setup):
    root, records = setup
    view = mixed.split(root, Client())
    with pytest.raises(ComputerError, match='approval_required'):
        mixed.approve(root, 'f'*64)
    Path(records[0]['path']).write_bytes(b'changed')
    with pytest.raises(ComputerError, match='changed_source'):
        mixed.approve(root, view['plan_sha256'])


def test_unapproved_checklist_does_not_prepare(setup):
    root, _ = setup
    mixed.split(root, Client())
    with pytest.raises(ComputerError, match='prepare_unavailable'):
        mixed.prepare(root, Client())
    assert not list(root.glob('step-*-intent.json'))


def test_windows_child_success_passes_batch_and_restart_does_not_replay(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    token = view['current']['plan_sha256']
    assert view['state'] == 'preview'
    with pytest.raises(ComputerError, match='child_approval_required'):
        mixed.execute(root, 'b'*64)
    done = mixed.execute(root, token)
    assert done['current_index'] == 1 and done['state'] == 'ready'
    assert done['records'] == setup[1] and len(backend.calls) == 1
    assert mixed.inspect(root) == done
    assert len(backend.calls) == 1


def test_child_success_parent_gap_is_reconciled_without_dispatch(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    binding = {k: v for k, v in view['current'].items() if k != 'summary'}
    token = binding['plan_sha256']
    mixed._save(root/f'step-0-dispatch-{token}.json', {'binding_sha256': digest(binding)})
    task.run(binding['task_root'], backend)
    assert mixed.inspect(root)['state'] == 'child_verified'
    done = mixed.execute(root, token)
    assert done['current_index'] == 1 and len(backend.calls) == 1


def test_claim_without_any_child_effect_is_not_replayed(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    binding = {k: v for k, v in view['current'].items() if k != 'summary'}
    token = binding['plan_sha256']
    mixed._save(root/f'step-0-dispatch-{token}.json', {'binding_sha256': digest(binding)})
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        mixed.execute(root, token)
    assert backend.calls == []


def test_unknown_windows_effect_never_creates_or_replays_child(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    token = view['current']['plan_sha256']
    backend.result = {'ok': False, 'state': 'unknown', 'effects': 'unknown'}
    assert mixed.execute(root, token)['state'] == 'unknown'
    for operation in [lambda: mixed.execute(root, token), lambda: mixed.resume_preview(root),
                      lambda: mixed.prepare(root, Client())]:
        with pytest.raises(ComputerError):
            operation()
    assert len(backend.calls) == 1 and not (root/'step-1-intent.json').exists()


def test_safe_windows_pause_resumes_original_task_remaining_only(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch,
        conditions=[condition(), condition('Downloads')])
    token = view['current']['plan_sha256']
    child = view['current']['task_root']
    paused = mixed.execute(root, token, pause_after_step=True)
    assert paused['state'] == 'paused' and len(backend.calls) == 1
    restored = mixed.resume_preview(root)
    assert restored['current']['task_root'] == child
    finished = mixed.execute(root, token)
    assert finished['current_index'] == 1 and len(backend.calls) == 2


def test_changed_completed_child_receipt_blocks_restore(setup, monkeypatch):
    root, view, backend = windows_plan(setup, monkeypatch)
    mixed.execute(root, view['current']['plan_sha256'])
    receipt = next(Path(view['current']['task_root']).rglob('receipt.json'))
    receipt.write_text('{"changed":true}', encoding='utf-8')
    with pytest.raises(ComputerError):
        mixed.inspect(root)
    assert len(backend.calls) == 1


def test_planning_interrupt_is_durable_without_repeated_call(setup, monkeypatch):
    from agent_service import windows_access, windows_intent
    root, _ = ready(setup)
    backend = Backend()
    backend.provider_binding = deepcopy(PROVIDER_BINDING)
    observe = backend.observe
    backend.observe = lambda window, *, stop: {
        **observe(window, stop=stop), 'scope': 'visible_controls', 'application': 'explorer'}
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', lambda: backend)
    calls = []
    def failure(*args, **kwargs):
        calls.append(True)
        raise RuntimeError('model response lost')
    monkeypatch.setattr(windows_intent, 'propose', failure)
    with pytest.raises(RuntimeError):
        mixed.prepare(root, Client())
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError, match='prepare_unavailable'):
        mixed.prepare(root, Client())
    assert calls == [True]


def test_final_outputs_require_all_steps(setup):
    with pytest.raises(ComputerError, match='not_complete'):
        mixed.outputs(setup[0])


@pytest.fixture
def office_setup(tmp_path, monkeypatch):
    from openpyxl import Workbook
    from agent_service import office_handoff
    monkeypatch.setattr(mixed, 'ROOT', tmp_path)
    records = []
    for index in range(2):
        path = tmp_path / f'preserved-{index}.xlsx'
        book = Workbook()
        book.active['A1'] = index + 1
        book.active['A2'] = '=SUM(A1:A1)'
        book.save(path)
        book.close()
        records.append({'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()})
    def refs(rows, *, base):
        assert all(sha256(Path(r['path']).read_bytes()).hexdigest() == r['sha256'] for r in rows)
        return [{'artifact': r['path'], 'sha256': r['sha256']} for r in rows]
    monkeypatch.setattr(mixed, 'select_outputs', refs)
    monkeypatch.setattr(office_handoff, 'verify_references', lambda *a, **k: None)
    original_create = mixed.ComputerSession.create
    monkeypatch.setattr(mixed.ComputerSession, 'create', lambda: original_create(tmp_path/'sessions'))
    monkeypatch.setattr(mixed.adapter, 'current_candidate', lambda: 'c'*64)
    monkeypatch.setattr(mixed.adapter, 'status', lambda *a: {'remaining': 2, 'trial_passed': True})
    rows = [{**STEPS[1], 'source_ids': ['s2', 's1']}, STEPS[0]]
    root = mixed.create('先修改原第一份Excel，再选Documents', records, [WINDOW],
                        parent=tmp_path/'mixed', task_base=tmp_path)
    view = mixed.split(root, Client({'steps': rows}))
    mixed.approve(root, view['plan_sha256'])
    return root, records


class OfficeClient:
    calls = 0

    def complete(self, system, context, **kwargs):
        self.calls += 1
        value = json.loads(context)
        # source_ids are deliberately reversed: e2 is logical slot s1.
        target = next(row['target'] for row in value['files'][1]['content'] if row.get('editable'))
        return {'kind': 'edits', 'changes': [{'target': target, 'after': 3}]}


def test_office_qualification_blocks_before_model(office_setup, monkeypatch):
    root, _ = office_setup
    monkeypatch.setattr(mixed.adapter, 'status', lambda *a: {'remaining': 0, 'trial_passed': True})
    client = OfficeClient()
    with pytest.raises(ComputerError, match='qualification_unavailable'):
        mixed.prepare(root, client)
    assert client.calls == 0
    assert mixed.inspect(root)['state'] == 'ready'
    assert not (root/'step-0-intent.json').exists()
    assert not list((mixed.ROOT/'sessions').glob('computer-*'))
    # Once the ordinary reviewed gate permits it, continue this same step;
    # no replacement root, old unknown claim or duplicate model request.
    monkeypatch.setattr(mixed.adapter, 'status', lambda *a: {'remaining': 1, 'trial_passed': True})
    assert mixed.prepare(root, client)['state'] == 'preview'
    assert client.calls == 1


def test_office_real_scope_and_intent_bind_sparse_edit_to_reversed_slot(office_setup, monkeypatch, tmp_path):
    root, records = office_setup
    client = OfficeClient()
    view = mixed.prepare(root, client)
    assert view['state'] == 'preview' and client.calls == 1
    current = view['current']
    assert [e['id'] for e in current['plan']['goal']['edits']] == ['e2']
    output = tmp_path/'edited'/'edit'
    output.mkdir(parents=True)
    artifact = output/'edited-spreadsheet.xlsx'
    artifact.write_bytes(b'native-output-placeholder-for-parent-mapping-test')
    native_artifact = {'path': str(artifact), 'sha256': sha256(artifact.read_bytes()).hexdigest()}
    from agent_service.computer_agent_tools import _save as save_tool
    save_tool(output/'edit-manifest.json', {'source_root': current['plan']['goal']['edits'][0]['source_root']})
    monkeypatch.setattr(mixed, '_child', lambda binding: {'state': 'verified'})
    monkeypatch.setattr(mixed.adapter, '_verified', lambda *a: {'artifacts': [native_artifact], 'evidence_sha256': 'a'*64})
    session = Path(current['session_root'])
    run = session/'goals'/(current['plan_sha256']+'.run')
    run.mkdir()
    (run/'outcome.json').write_text('{"ok":true}', encoding='utf-8')
    binding = {key: val for key, val in current.items() if key != 'summary'}
    proof = mixed._proof(binding, records, mixed._config(root)[1])
    assert proof['records'] == [native_artifact, records[1]]


def test_office_preview_reuses_paid_plan_and_exact_adapter_execution(office_setup, monkeypatch):
    root, _ = office_setup
    client = OfficeClient()
    view = mixed.prepare(root, client)
    assert mixed.prepare(root, client) == view and client.calls == 1
    calls = []
    def failed_execution(store, candidate, session, plan, **kwargs):
        assert (root/f'step-0-dispatch-{plan["sha256"]}.json').exists()
        calls.append((candidate, str(session.root), plan['sha256'], kwargs['approval']))
        raise RuntimeError('simulated process exit before child result')
    monkeypatch.setattr(mixed.adapter, 'execute', failed_execution)
    token = view['current']['plan_sha256']
    with pytest.raises(RuntimeError):
        mixed.execute(root, token)
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        mixed.execute(root, token)
    assert calls == [('c'*64, view['current']['session_root'], token, token)]


def test_office_resume_preserves_session_candidate_and_uses_adapter_resume(office_setup, monkeypatch):
    root, _ = office_setup
    view = mixed.prepare(root, OfficeClient())
    original = view['current']
    binding = {k: v for k, v in original.items() if k != 'summary'}
    mixed._save(root/f'step-0-dispatch-{original["plan_sha256"]}.json', {'binding_sha256': digest(binding)})
    monkeypatch.setattr(mixed, '_child', lambda child: {'state': 'paused', 'resumable': True})
    monkeypatch.setattr(mixed.adapter, 'owns_recovery', lambda *a: {'candidate': 'c'*64, 'index': 2})
    recovery = {**original['plan'], 'recovery': {'parent_run': 'retained-original-run'}, 'sha256': 'd'*64}
    monkeypatch.setattr(mixed.adapter, 'prepare_resume', lambda *a, **k: {'plan': recovery})
    restored = mixed.resume_preview(root)
    assert restored['current']['session_root'] == original['session_root']
    assert restored['current']['candidate'] == original['candidate']
    assert restored['current']['plan'] == recovery and restored['state'] == 'preview'
    calls = []
    def resumed(store, candidate, session, plan, **kwargs):
        calls.append((candidate, str(session.root), plan, kwargs['approval']))
    monkeypatch.setattr(mixed.adapter, 'resume', resumed)
    mixed.execute(root, 'd'*64)
    assert calls == [('c'*64, original['session_root'], recovery, 'd'*64)]


def test_changed_parent_step_intent_cannot_bind_another_child(setup, monkeypatch):
    root, _, backend = windows_plan(setup, monkeypatch)
    path = root/'step-0-intent.json'
    value = task._load(path)[0]
    value['records'] = []
    path.write_text(json.dumps({'schema': 1, 'payload': value, 'sha256': digest(value)}), encoding='utf-8')
    with pytest.raises(ComputerError, match='evidence_changed'):
        mixed.inspect(root)
    assert backend.calls == []


class RejectionClient:
    def __init__(self, kind='unsupported'):
        self.calls = 0
        self.kind = kind

    def complete(self, *args, **kwargs):
        self.calls += 1
        return {'kind': self.kind, 'reason': 'Please separate final delivery from file editing.'}


@pytest.fixture
def rejected_office(office_setup):
    root, records = office_setup
    client = RejectionClient()
    view = mixed.prepare(root, client)
    assert view['state'] == 'clarification' and client.calls == 1
    return root, records, client, view


def test_explicit_rejection_is_readonly_clarification_and_never_automatically_retried(rejected_office):
    root, _, client, view = rejected_office
    assert view['clarification']['reason'] == 'Please separate final delivery from file editing.'
    assert view['clarification']['source_ids'] == ['s2', 's1']
    assert mixed.inspect(root) == view
    with pytest.raises(ComputerError, match='prepare_unavailable'):
        mixed.prepare(root, client)
    assert client.calls == 1
    assert not list(root.glob('step-0-dispatch-*.json'))
    assert not list(root.glob('step-0-revision-*.json'))


def test_reviewed_revision_preserves_old_attempt_and_reuses_exact_latest_source_slots(rejected_office):
    root, records, _, old_view = rejected_office
    old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.glob('*.json')}
    old_session = Path(mixed._load(root/'step-0-intent.json')['session_root'])
    old_session_inventory = task._inventory(old_session)
    revised = mixed.revise(root, 'Change only the first original workbook A1 to 4.', ['s1'])
    assert revised['state'] == 'ready' and revised['records'] == records
    assert revised['current_index'] == old_view['current_index']
    assert revised['steps'] == old_view['steps']
    assert revised['current_step']['source_ids'] == ['s1']
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    class RevisionClient:
        calls = 0

        def complete(self, system, context, **kwargs):
            self.calls += 1
            data = json.loads(context)
            assert data['instruction'] == revised['current_step']['instruction']
            assert len(data['files']) == 1
            target = next(row['target'] for row in data['files'][0]['content'] if row.get('editable'))
            return {'kind': 'edits', 'changes': [{'target': target, 'after': 4}]}
    client = RevisionClient()
    preview = mixed.prepare(root, client)
    assert preview['state'] == 'preview' and client.calls == 1
    assert preview['current']['source_ids'] == ['s1']
    assert preview['current']['input_records'] == records
    assert preview['current']['plan']['instruction'] == revised['current_step']['instruction']
    assert preview['current']['session_root'] != str(old_session)
    assert (root/'step-0-revision-1-plan.json').exists()
    assert mixed.prepare(root, client) == preview and client.calls == 1
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in old.items())
    assert task._inventory(old_session) == old_session_inventory


@pytest.mark.parametrize('instruction,sources', [('', ['s1']), ('new edit', []),
    ('new edit', ['s3']), ('new edit', ['s1', 's1']), ('new edit', 's1')])
def test_revision_requires_explicit_bounded_instruction_and_existing_subset(rejected_office, instruction, sources):
    root, _, _, _ = rejected_office
    with pytest.raises(ComputerError, match='revision_invalid'):
        mixed.revise(root, instruction, sources)
    assert not list(root.glob('step-0-revision-*.json'))


@pytest.mark.parametrize('file', ['request.json', 'context.json', 'response.json', 'outcome.json',
                                  'sources.json', 'selection.json', 'artifact-references.json'])
def test_rejection_requires_complete_authentic_planner_evidence(rejected_office, file):
    root, _, _, _ = rejected_office
    result = mixed._load(root/'step-0-response.json')
    path = Path(result['office_result']['record'])/file
    path.write_text('{}', encoding='utf-8')
    with pytest.raises((ComputerError, ValueError)):
        mixed.revise(root, 'Change only A1 to 4.', ['s1'])
    assert not list(root.glob('step-0-revision-*.json'))


@pytest.mark.parametrize('effect', ['run', 'dispatch', 'resume', 'complete', 'future'])
def test_rejected_attempt_with_effect_or_unexpected_child_cannot_be_revised(rejected_office, effect):
    root, _, _, _ = rejected_office
    if effect == 'run':
        session = Path(mixed._load(root/'step-0-intent.json')['session_root'])
        (session/'goals'/'unknown.run').mkdir(parents=True)
    else:
        name = {'dispatch': 'step-0-dispatch-'+'a'*64+'.json', 'resume': 'step-0-resume-1.json',
                'complete': 'step-0-complete.json', 'future': 'step-1-intent.json'}[effect]
        mixed._save(root/name, {'synthetic_unexpected_effect': True})
    with pytest.raises(ComputerError):
        mixed.revise(root, 'Change only A1 to 4.', ['s1'])
    assert not list(root.glob('step-0-revision-*.json'))


def test_missing_paid_response_remains_unknown_and_cannot_be_revised(office_setup, monkeypatch):
    from agent_service import office_intent
    root, _ = office_setup
    monkeypatch.setattr(office_intent, 'propose', lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError('lost response after request')))
    with pytest.raises(RuntimeError):
        mixed.prepare(root, RejectionClient())
    assert mixed.inspect(root)['state'] == 'planning_pending'
    with pytest.raises(ComputerError, match='revision_unavailable'):
        mixed.revise(root, 'Change only A1 to 4.', ['s1'])
    assert not list(root.glob('step-0-revision-*.json'))


def test_revision_chain_has_bounded_attempts_and_cannot_widen_sources(rejected_office):
    root, _, _, _ = rejected_office
    client = RejectionClient('clarify')
    for n in range(1, 5):
        assert mixed.revise(root, f'Change A1 to {n+3}.', ['s1'])['state'] == 'ready'
        current = mixed.prepare(root, client)
        assert current['state'] == 'clarification'
        assert current['clarification']['revision_count'] == n
        if n == 1:
            with pytest.raises(ComputerError, match='revision_invalid'):
                mixed.revise(root, 'Use another original source.', ['s2'])
    with pytest.raises(ComputerError, match='revision_limit'):
        mixed.revise(root, 'Change A1 to 9.', ['s1'])
    assert client.calls == 4


def test_changed_rejection_after_revision_invalidates_followup(rejected_office):
    root, _, _, _ = rejected_office
    mixed.revise(root, 'Change only A1 to 4.', ['s1'])
    result = mixed._load(root/'step-0-response.json')
    record = Path(result['office_result']['record'])
    (record/'unexpected.json').write_text('{}', encoding='utf-8')
    with pytest.raises(ComputerError, match='evidence_changed'):
        mixed.inspect(root)


@pytest.mark.parametrize('revised', [False, True])
def test_orphan_response_without_intent_never_becomes_a_new_paid_attempt(office_setup, revised):
    root, _ = office_setup
    if revised:
        assert mixed.prepare(root, RejectionClient())['state'] == 'clarification'
        mixed.revise(root, 'Change only A1 to 4.', ['s1'])
    prefix = 'step-0-revision-1' if revised else 'step-0'
    mixed._save(root/(prefix+'-response.json'), {'plan': None, 'reason': 'orphan'})
    client = RejectionClient()
    with pytest.raises(ComputerError, match='planning_orphan_response'):
        mixed.prepare(root, client)
    assert client.calls == 0
    assert not (root/(prefix+'-intent.json')).exists()


def test_revised_preview_dispatch_interrupt_and_owned_resume_preserve_prefix_and_source_slot(
        rejected_office, monkeypatch):
    root, records, _, _ = rejected_office
    revised = mixed.revise(root, 'Change only the first original workbook A1 to 4.', ['s1'])
    class Client:
        def complete(self, system, context, **kwargs):
            data = json.loads(context)
            target = next(row['target'] for row in data['files'][0]['content'] if row.get('editable'))
            return {'kind': 'edits', 'changes': [{'target': target, 'after': 4}]}
    preview = mixed.prepare(root, Client())
    original = preview['current']
    binding = {k: v for k, v in original.items() if k != 'summary'}
    assert mixed._plans(root, 0) == [root/'step-0-revision-1-plan.json']
    source = read_record(Path(original['plan']['goal']['edits'][0]['source_root'])/'source.json')
    assert source['original'] == records[0]['path'] and binding['source_ids'] == ['s1']
    calls = []
    def interrupted(store, candidate, session, plan, **kwargs):
        assert mixed._load(root/f'step-0-dispatch-{plan["sha256"]}.json') == {'binding_sha256': digest(binding)}
        calls.append(('execute', candidate, str(session.root), plan['sha256'], kwargs['approval']))
        raise RuntimeError('interrupted after durable dispatch claim')
    monkeypatch.setattr(mixed.adapter, 'execute', interrupted)
    token = original['plan_sha256']
    with pytest.raises(RuntimeError):
        mixed.execute(root, token)
    with pytest.raises(ComputerError, match='unknown_no_replay'):
        mixed.execute(root, token)
    with pytest.raises(ComputerError, match='revision_unavailable'):
        mixed.revise(root, 'Try another edit.', ['s1'])
    assert len(calls) == 1
    # Bookkeeping-only substitute for the original recovery verifier: permit a
    # proven safe pause, then exercise this revised binding's owned continuation.
    monkeypatch.setattr(mixed, '_child', lambda child: {'state': 'paused', 'resumable': True})
    monkeypatch.setattr(mixed.adapter, 'owns_recovery', lambda *a: {'candidate': 'c'*64, 'index': 2})
    recovery = {**original['plan'], 'sha256': 'd'*64, 'recovery': {
        'parent_run': str(Path(original['session_root'])/'goals'/(token+'.run'))}}
    monkeypatch.setattr(mixed.adapter, 'prepare_resume', lambda *a, **k: {'plan': recovery})
    restored = mixed.resume_preview(root)
    assert restored['current']['source_ids'] == ['s1']
    assert restored['current']['input_records'] == records
    assert restored['current']['plan']['instruction'] == revised['current_step']['instruction']
    assert restored['current']['session_root'] == original['session_root']
    assert restored['current']['previous_sha256'] == digest(binding)
    assert mixed._plans(root, 0) == [root/'step-0-revision-1-plan.json', root/'step-0-resume-1.json']
    monkeypatch.setattr(mixed.adapter, 'resume', lambda store, candidate, session, plan, **kwargs:
        calls.append(('resume', candidate, str(session.root), plan['sha256'], kwargs['approval'])))
    mixed.execute(root, recovery['sha256'])
    assert calls == [('execute', 'c'*64, original['session_root'], token, token),
                     ('resume', 'c'*64, original['session_root'], 'd'*64, 'd'*64)]


def test_split_prompt_keeps_artifact_handoff_out_of_office_subinstruction():
    assert 'final delivery action' in mixed.SYSTEM
    assert 'do not put artifact' in mixed.SYSTEM
