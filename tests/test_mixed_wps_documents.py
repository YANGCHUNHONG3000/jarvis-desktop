"""WPS identity/recovery tests: native proof files, no desktop or model calls."""
from copy import deepcopy
from pathlib import Path
import json

import pytest

from agent_service import mixed_tasks as mixed, mixed_wps_documents as docs
from agent_service import windows_access as access, windows_auto, windows_task as task
from agent_service import windows_visual_binding as binding
from agent_service.computer import ComputerError, digest
from test_mixed_tasks import setup, Client, STEPS
from test_windows_task import Backend, control
from test_windows_visual_rebind import attested


@pytest.fixture
def wps(setup, monkeypatch, tmp_path):
    _, records = setup
    image = tmp_path / 'wps.exe'
    image.write_bytes(b'installed')
    old = {'hwnd': 100, 'pid': 200, 'created': 'first', 'image': str(image.resolve()),
           'class_name': 'XLMAIN', 'title': 'same.docx', 'profile': 'observe_only'}
    new = {**old, 'hwnd': 101, 'pid': 201, 'created': 'second'}
    path = tmp_path / 'original' / 'same.docx'
    path.parent.mkdir()
    path.write_bytes(b'original document')
    original = {'schema': 1, **binding._file(path), 'format': 'docx', 'application': 'wps',
                'registered_app': str(image.resolve()), 'read_only': False, 'saved': True}
    monkeypatch.setattr(access, '_wps', lambda w: w.get('class_name') == 'XLMAIN')
    policy = access.AutoWindowsBackend.allowed

    class WpsBackend(Backend):
        provider_binding = deepcopy(windows_auto.PROVIDER_BINDING)
        allowed = staticmethod(policy)

        def __init__(self):
            super().__init__(control('Review', type='TabItem', patterns=['select'], bounds=[1, 1, 40, 20]),
                             control('View', type='TabItem', patterns=['select'], bounds=[50, 1, 90, 20]))
            self.document = deepcopy(original)
            self.reads = 0

        def observe(self, window, *, stop):
            return {**super().observe(window, stop=stop), 'scope': 'visible_controls',
                    'application': 'wps', 'dialogs': []}

        def visual_document_identity(self, window, *, stop):
            self.reads += 1
            return attested(self.document, window, tmp_path / 'native' / str(self.reads))

        def window_presence(self, window, *, stop):
            return window['hwnd'] != old['hwnd']

        def list_windows(self, *, stop):
            return [deepcopy(new)]

    backend = WpsBackend()
    monkeypatch.setattr(access, 'AutoWindowsBackend', lambda: backend)
    monkeypatch.setattr(access, 'backend_for_binding', lambda _: backend)
    monkeypatch.setattr(windows_auto, 'verify_result', lambda *args: None)
    root = mixed.create('Review then View then edit Excel', records, [old],
                        parent=tmp_path / 'wps-mixed', task_base=tmp_path)
    steps = deepcopy(STEPS)
    steps[0]['instruction'] = 'Select Review then View'
    view = mixed.split(root, Client({'steps': steps}))
    mixed.approve(root, view['plan_sha256'])

    class GoalClient:
        calls = 0

        def complete(self, system, context, **kwargs):
            self.calls += 1
            candidates = json.loads(context)['windows'][0]['candidates']
            return {'conditions': [{'id': next(r['id'] for r in candidates if r['label'] == name),
                                   'state': 'selected', 'value': True, 'retain': False}
                                  for name in ('Review', 'View')]}

    return root, old, new, backend, GoalClient(), original


def prepare(wps):
    root, old, new, backend, client, original = wps
    return mixed.prepare(root, client)


def propose(wps):
    root, old, new, backend, client, original = wps
    return mixed.propose_window_rebind(root, 'w1', new, backend=backend)


def approved(wps):
    root, _, _, backend, _, _ = wps
    view = propose(wps)
    return mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)


def other_document(wps):
    root, old, new, backend, client, original = wps
    path = Path(original['path']).parent.parent / 'other' / 'same.docx'
    path.parent.mkdir()
    path.write_bytes(Path(original['path']).read_bytes())
    backend.document = {**original, **binding._file(path)}


def test_original_document_and_native_proof_bound_before_model(wps):
    view = prepare(wps)
    root, old, _, backend, client, _ = wps
    record = root / 'windows-planning' / 'step-0'
    rows = mixed._load(record / 'documents.json')
    assert rows == view['current']['windows_documents']
    assert rows[0]['window'] == old and backend.reads == 1 and client.calls == 1
    assert mixed._load(record / 'request.json')['documents_sha256'] == digest(rows)
    assert mixed._load(root / 'step-0-intent.json')['windows_planning_schema'] == 3
    assert task._load(Path(view['current']['task_root']) / 'task.json')[0]['stage_binding']['root'] == str(root)


@pytest.mark.parametrize('phase', ['propose', 'approve', 'execute', 'direct'])
def test_same_named_different_path_is_rejected_without_actions(wps, phase):
    view = prepare(wps)
    root, old, new, backend, client, original = wps
    if phase == 'approve':
        view = propose(wps)
    elif phase in {'execute', 'direct'}:
        view = approved(wps)
    other_document(wps)
    if phase == 'propose':
        operation = lambda: propose(wps)
    elif phase == 'approve':
        operation = lambda: mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    elif phase == 'execute':
        operation = lambda: mixed.execute(root, view['current']['plan_sha256'])
    else:
        concrete = {k: v for k, v in view['current'].items() if k != 'summary'}
        task._save(root / f'step-0-dispatch-{view["current"]["plan_sha256"]}.json',
                   {'binding_sha256': digest(concrete)})
        operation = lambda: task.run(view['current']['task_root'], backend)
    with pytest.raises(ComputerError, match='mixed_wps_document_changed'):
        operation()
    assert backend.calls == []
    if phase == 'propose':
        assert not (root / 'window-rebind').exists()
        backend.document = original
        assert propose(wps)['state'] == 'window_rebind_review'


def test_initial_dispatch_checks_active_document_and_direct_parent_approval(wps):
    view = prepare(wps)
    root, _, _, backend, _, _ = wps
    with pytest.raises(ComputerError, match='approval_required'):
        task.run(view['current']['task_root'], backend)
    other_document(wps)
    with pytest.raises(ComputerError, match='mixed_wps_document_changed'):
        mixed.execute(root, view['current']['plan_sha256'])
    assert not backend.calls


def test_resume_only_remaining_with_original_budget_and_immutable_child(wps):
    view = prepare(wps)
    root, old, new, backend, client, _ = wps
    paused = mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    assert paused['state'] == 'paused' and len(backend.calls) == 1
    child = Path(view['current']['task_root'])
    before = task._inventory(child)
    view = approved(wps)
    info = view['window_rebind']
    assert info['schema'] == 3 and info['remaining_ids'] == ['target_2']
    assert info['remaining_goal']['max_steps'] == 11
    assert binding.same_document(info['documents']['old'], info['documents']['new'])
    assert info['documents']['old']['native_proof'] != info['documents']['new']['native_proof']
    done = mixed.execute(root, view['current']['plan_sha256'])
    assert done['current_index'] == 1 and len(backend.calls) == 2 and client.calls == 1
    assert task._inventory(child) == before


def test_missing_original_document_cannot_be_filled_from_new_window(wps):
    root, _, _, backend, client, _ = wps
    with pytest.raises(ComputerError, match='original_required'):
        propose(wps)
    assert backend.reads == 0 and client.calls == 0


def test_original_native_proof_change_blocks_recovery(wps):
    view = prepare(wps)
    row = view['current']['windows_documents'][0]
    (Path(row['document']['native_proof']['root']) / 'native-outcome.json').write_text('{}')
    with pytest.raises(ComputerError, match='document_proof_changed'):
        propose(wps)
    assert not wps[3].calls


def test_identity_failure_before_model_never_fabricates_a_baseline(wps, monkeypatch):
    root, _, _, backend, client, _ = wps
    def unavailable(*args, **kwargs):
        raise ComputerError('windows_visual_document_unsaved')
    monkeypatch.setattr(backend, 'visual_document_identity', unavailable)
    with pytest.raises(ComputerError, match='document_unsaved'):
        prepare(wps)
    assert client.calls == 0 and not backend.calls
    with pytest.raises(ComputerError):
        propose(wps)
    assert client.calls == 0


def test_repeated_wps_rebind_keeps_all_ancestor_action_costs(wps):
    view = prepare(wps)
    root, old, new, backend, _, _ = wps
    mixed.execute(root, view['current']['plan_sha256'], pause_after_step=True)
    view = approved(wps)
    backend.result = {'ok': False, 'state': 'failed', 'effects': 'none', 'code': 'known_failure'}
    failed = mixed.execute(root, view['current']['plan_sha256'])
    assert failed['state'] == 'failed' and len(backend.calls) == 2
    third = {**new, 'hwnd': 102, 'pid': 202, 'created': 'third'}
    backend.window_presence = lambda window, **kwargs: window['hwnd'] not in {100, 101}
    backend.list_windows = lambda **kwargs: [deepcopy(third)]
    view = mixed.propose_window_rebind(root, 'w1', third, backend=backend)
    assert view['window_rebind']['remaining_goal']['max_steps'] == 10
    view = mixed.approve_window_rebind(root, view['window_rebind']['proposal_sha256'], backend=backend)
    backend.result = None
    done = mixed.execute(root, view['current']['plan_sha256'])
    assert done['current_index'] == 1 and len(backend.calls) == 3


def test_worker_document_recheck_prevents_same_hwnd_tab_switch(monkeypatch, tmp_path):
    from test_windows_access import control as native_control, observation, native_fixture
    c = {**native_control(), 'type': 'TabItem', 'patterns': ['select'], 'name': 'Review', 'selected': False}
    observed = {**observation(c), 'application': 'wps'}
    native_fixture(monkeypatch, observed, {c['id']: object()})
    request = {'op': 'act', 'window': observed['window'], 'control': c, 'action': 'select',
               'value': '', 'before_sha': digest(observed), 'mixed_document': {'frozen': True}}
    calls = []
    def reject(document, window, check):
        calls.append(document)
        raise ComputerError('mixed_wps_document_changed')
    monkeypatch.setattr(docs, 'native_preflight', reject)
    with pytest.raises(ComputerError, match='mixed_wps_document_changed'):
        access._perform(request, tmp_path, lambda: None, [0])
    assert calls == [{'frozen': True}] and not (tmp_path / 'native-intent.json').exists()


@pytest.mark.parametrize('dialog,blocked,allowed', [
    ({'dialog_kind': 'find', 'title': '查找和替换'}, False, True),
    ({'dialog_kind': 'find', 'title': 'Find'}, False, True),
    ({'dialog_kind': 'open_file', 'title': '打开'}, False, False),
    ({'dialog_kind': 'find', 'title': 'Security'}, False, False),
    ({'dialog_kind': 'find', 'title': '查找和替换'}, True, False),
])
def test_mixed_find_opt_in_does_not_admit_other_dialogs(wps, monkeypatch, dialog, blocked, allowed):
    from types import SimpleNamespace
    from agent_service import computer_uia as uia, windows_file_dialog as files
    from agent_service import windows_workbook_binding as books
    root, old, _, backend, _, original = wps
    observed = backend.observe(old, stop=lambda: False)
    observed['dialogs'] = [dialog]
    if blocked:
        observed['blocked_reason'] = 'owned_window_requires_manual_attention'
    monkeypatch.setattr(uia, '_recheck', lambda selected: deepcopy(old))
    monkeypatch.setattr(access, '_observe', lambda *args, **kwargs: (deepcopy(observed), {}))
    app = SimpleNamespace(ActiveDocument=SimpleNamespace(FullName=original['path']))
    monkeypatch.setattr(files, '_document_application', lambda *args: (None, app))
    def no_workbook(*args):
        raise ComputerError('windows_workbook_anchor_unavailable')
    monkeypatch.setattr(books, '_workbook_application', no_workbook)
    monkeypatch.setattr(files, 'document_status', lambda *args: {'active': True, 'saved': True, 'read_only': False})
    with pytest.raises(ComputerError, match='identity_unavailable'):
        binding.capture(old, lambda: None)
    if allowed:
        assert binding.capture(old, lambda: None, allow_find=True)['path'] == original['path']
    else:
        with pytest.raises(ComputerError, match='identity_unavailable'):
            binding.capture(old, lambda: None, allow_find=True)


def test_mixed_find_native_request_proof_requires_explicit_contract(wps):
    from hashlib import sha256
    root, old, _, backend, _, original = wps
    document = backend.visual_document_identity(old, stop=lambda: False)
    path = Path(document['native_proof']['root']) / 'native-request.json'
    path.write_text(json.dumps({'op': 'visual_document_identity', 'window': old, 'allow_find': True}))
    document['native_proof']['request_sha256'] = sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ComputerError, match='proof_changed'):
        binding.verify(document, window=old)
    binding.verify(document, window=old, allow_find=True)


def test_split_observe_only_profile_keeps_reviewed_find_checkbox_capability(wps):
    root, old, _, backend, _, _ = wps
    config = mixed._load(root / 'manifest.json')
    root = mixed.create('Check visible Find options then edit Excel A1.', config['records'], [old],
                        parent=root.parent / 'profile-case', task_base=config['task_base'])
    response = {'unsupported': 'This window is observe-only.'}
    with pytest.raises(ComputerError, match='mixed_split_unsupported'):
        mixed.split(root, Client(response))
    original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob('*') if p.is_file()
                and p.name != 'task.lease'}
    view = mixed.answer(root, 'Only the visible case-sensitive and whole-word Find checkboxes, once each.')
    assert view['state'] == 'split_required'

    class ProfileAwareClient:
        def complete(self, system, context, **kwargs):
            assert 'Window profile observe_only is the native enumeration category' in system
            assert '区分大小写' in system and '全字匹配' in system
            assert 'separate approval' in system and 'does not establish control availability' in system
            data = json.loads(context)
            assert data['windows'] == [{'id': 'w1', 'title': old['title'], 'profile': 'observe_only'}]
            steps = deepcopy(STEPS)
            steps[0]['instruction'] = 'Check the visible case-sensitive and whole-word Find checkboxes once each.'
            return {'steps': steps}

    view = mixed.split(root, ProfileAwareClient())
    assert view['state'] == 'review' and not backend.calls and backend.reads == 0
    assert mixed._load(root / 'manifest.json')['windows'][0]['profile'] == 'observe_only'
    assert mixed._load(root / 'split-response.json') == response
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in original.items())


def test_legacy_find_rejection_rebuilds_unchanged_then_revision_uses_v3(wps):
    from agent_service import windows_intent, windows_controls
    from test_mixed_clarification import rewrite, snapshot
    root, old, _, backend, _, _ = wps
    checkbox = control('区分大小写(H)', type='CheckBox', patterns=['toggle'], checked=0,
        owner_hwnd=900, bounds=[1, 1, 40, 20], ancestors=[
            {'type': 'Window', 'name': '查找和替换', 'automation_id': ''}])
    field = control('查找内容(N)', type='ComboBox', patterns=['set_value'], value='',
                    owner_hwnd=900, ancestors=deepcopy(checkbox['ancestors']))
    backend.controls = [checkbox, field]
    observe = backend.observe
    backend.observe = lambda window, *, stop: {**observe(window, stop=stop),
        'dialogs': [{'hwnd': 900, 'title': '查找和替换', 'dialog_kind': 'find'}]}
    class EmptyClient:
        def complete(self, *args, **kwargs): return {'conditions': []}
    view = mixed.prepare(root, EmptyClient())
    record = root / 'windows-planning' / 'step-0'
    request = mixed._load(record / 'request.json')
    assert request['schema'] == 3 and '区分大小写' in request['context']
    observations = mixed._load(record / 'observations.json')
    with windows_controls.find_option_policy(False):
        legacy, _ = windows_intent._context(request['instruction'], observations, policy=backend)
    assert [r['label'] for r in json.loads(legacy)['windows'][0]['candidates']] == ['查找内容(N)']
    request.update(schema=2, context=legacy)
    rewrite(record / 'request.json', request)
    intent = mixed._load(root / 'step-0-intent.json')
    intent['windows_planning_schema'] = 2
    rewrite(root / 'step-0-intent.json', intent)
    assert mixed.inspect(root)['state'] == 'clarification'
    before = snapshot(root)
    mixed.answer(root, 'Only the visible case-sensitive checkbox, no search execution.')
    view = mixed.prepare(root, EmptyClient())
    revised = root / 'windows-planning' / 'step-0-revision-1'
    assert mixed._load(revised / 'request.json')['schema'] == 3
    assert '区分大小写' in mixed._load(revised / 'request.json')['context']
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == stamp for p, stamp in before.items())
