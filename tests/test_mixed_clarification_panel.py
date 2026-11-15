"""Clarification and automatic final handoff keep the original review gates."""
from copy import deepcopy
import pytest
from agent_service import mixed_tasks_panel as module
from agent_service.computer import ComputerError
from test_mixed_tasks_panel import panel, view, finish, run_worker, prepare_delivery


def test_windows_refusal_explains_missing_or_ambiguous_target_without_claiming_exact_cause():
    reason = module.clarification_reason({'clarification': {'reason': 'windows_intent_unsupported_or_ambiguous'}})
    assert '没有可唯一核验的目标' in reason and '暂不支持' in reason and '原来选择的窗口' in reason


def test_native_popup_pause_is_described_as_manual_attention():
    item = view('root', 'paused', kind='windows', resumable=True)
    item['current']['summary']['manual_attention'] = {'reason': 'owned_window_requires_manual_attention'}
    assert '等待处理应用弹窗' in module.state_line(item)
    assert module.actions(item)['execute'] and not module.actions(item)['observe']


def test_popup_with_unknown_effect_does_not_suggest_resume():
    item = view('root', 'unknown', kind='windows', resumable=False)
    item['current']['summary']['manual_attention'] = {'reason': 'owned_window_requires_manual_attention'}
    assert not module.manual_recovery(item)
    assert '操作结果待核查' in module.state_line(item)
    assert not any(module.actions(item).values())


def test_windows_answer_uses_original_window_subset_without_office_sources(panel, monkeypatch):
    from agent_service import model
    monkeypatch.setattr(model, 'CloudClient', lambda **kw: pytest.fail('local answer only'))
    panel.task_root = 'original-root'
    panel.view = view(panel.task_root, 'clarification', kind='windows')
    enabled = module.actions(panel.view)
    assert enabled['answer'] and not enabled['revise'] and not enabled['observe']
    calls, windows = [], ['w1']
    monkeypatch.setattr(module.core, 'answer', lambda root, text, ids, **kw:
                        calls.append((root, text, ids, kw)) or view(root, 'ready', kind='windows'))
    assert panel.answer('指的是左侧导航树中的 Documents', [], window_ids=windows)
    windows.clear()
    finish(panel)
    assert calls == [('original-root', '指的是左侧导航树中的 Documents', [], {'window_ids': ['w1']})]


def test_popup_acknowledgment_records_then_observes_without_execute(panel, monkeypatch):
    from agent_service import model
    panel.task_root = 'original-root'
    panel.view = view(panel.task_root, 'observation_blocked', kind='windows')
    assert {k for k, value in module.actions(panel.view).items() if value} == {'observe'}
    calls, client = [], object()
    monkeypatch.setattr(module.core, 'recover_observation', lambda root: calls.append(('recover', root)))
    monkeypatch.setattr(model, 'CloudClient', lambda **kw: calls.append(('client',)) or client)
    def prepare(root, actual_client, stop):
        assert actual_client is client
        calls.append(('observe', root))
        return view(root, 'preview', kind='windows')
    monkeypatch.setattr(module.core, 'prepare', prepare)
    monkeypatch.setattr(module.core, 'execute', lambda *a, **kw: pytest.fail('must review fresh proposal'))
    assert panel.reobserve()
    assert not calls
    finish(panel)
    assert calls == [('recover', 'original-root'), ('client',), ('observe', 'original-root')]
    assert panel.view['state'] == 'preview'


@pytest.mark.parametrize('state', ['ready', 'clarification', 'planning_pending', 'unknown', 'preview', 'complete'])
def test_popup_recovery_never_reinterprets_another_state(panel, state):
    panel.view = view('root', state, kind='windows')
    assert not panel.reobserve()


@pytest.mark.parametrize('state', ['split_clarification', 'split_required', 'split_pending'])
def test_unplanned_work_is_not_mislabeled_zero_remaining(state):
    label = module.state_line({'state': state, 'remaining_steps': 0})
    assert '尚未形成可执行清单' in label and '剩余 0 步' not in label


def test_split_exposes_only_authenticated_explicit_refusal(monkeypatch):
    monkeypatch.setattr(module.core, 'split', lambda *a: (_ for _ in ()).throw(ComputerError('mixed_split_unsupported')))
    result = {'state': 'split_clarification'}
    monkeypatch.setattr(module.core, 'inspect', lambda root: result)
    assert module.split_reviewed('same-root', object(), lambda: False) is result
    result['state'] = 'split_pending'
    with pytest.raises(ComputerError, match='mixed_split_unsupported'):
        module.split_reviewed('same-root', object(), lambda: False)


def test_split_never_turns_unknown_request_into_clarification(monkeypatch):
    monkeypatch.setattr(module.core, 'split', lambda *a: (_ for _ in ()).throw(ComputerError('mixed_split_pending_no_retry')))
    monkeypatch.setattr(module.core, 'inspect', lambda root: pytest.fail('unknown request must not be reinterpreted'))
    with pytest.raises(ComputerError, match='pending_no_retry'):
        module.split_reviewed('root', object(), lambda: False)


@pytest.mark.parametrize('state,next_state', [('split_clarification','split_required'), ('clarification','ready')])
def test_answer_records_on_same_task_without_client_or_execution(panel, monkeypatch, state, next_state):
    from agent_service import model
    monkeypatch.setattr(model, 'CloudClient', lambda **kw: pytest.fail('answer is local only'))
    panel.task_root = 'original-root'
    panel.view = view(panel.task_root, state)
    expected = view(panel.task_root, next_state)
    called = []
    monkeypatch.setattr(module.core, 'answer', lambda root, text, ids: called.append((root,text,ids)) or expected)
    selected = ['s2']
    assert panel.answer('只修改第二份文件的正文', selected)
    selected.clear()
    finish(panel)
    assert called == [('original-root', '只修改第二份文件的正文', ['s2'])]
    assert panel.task_root == 'original-root' and panel.view == expected


@pytest.mark.parametrize('state', ['review','preview','unknown','split_pending','planning_pending','complete'])
def test_no_answer_or_split_from_effectful_or_uncertain_state(panel, state):
    panel.view = view('root', state)
    assert not panel.answer('try again') and not panel.split()


def test_split_after_answer_uses_same_root_and_needs_review(panel, monkeypatch):
    from agent_service import model
    panel.task_root = 'original-root'
    panel.view = view(panel.task_root, 'split_required')
    monkeypatch.setattr(model, 'CloudClient', lambda **kw: object())
    called = []
    monkeypatch.setattr(module, 'split_reviewed', lambda root, client, stop: called.append(root) or view(root, 'review'))
    assert panel.split()
    finish(panel)
    assert called == ['original-root'] and panel.view['state'] == 'review'
    assert not panel.execute()


def setup_completion(panel, monkeypatch):
    captured = prepare_delivery(panel, monkeypatch)
    panel.view = view(panel.task_root, 'preview')
    panel.view['initial_records'] = deepcopy(panel._test['workspace']['payload']['records'])
    panel.delivery_anchor = deepcopy(panel._test['workspace'])
    monkeypatch.setattr(module.core, 'execute', lambda root, *args, **kw: view(root, 'complete'))
    return captured


@pytest.mark.parametrize('when', ['before_execute','restored_other_task'])
def test_old_checklist_never_auto_overwrites_a_newly_selected_batch(panel, monkeypatch, when):
    captured = setup_completion(panel, monkeypatch)
    panel._test['workspace']['payload']['records'] = [{'path': 'new.docx', 'sha256': 'b'*64}]
    panel._test['workspace']['payload']['source'] = {'path': 'new.docx', 'sha256': 'b'*64}
    if when == 'restored_other_task':
        panel.delivery_anchor = deepcopy(panel._test['workspace'])
    assert panel.execute()
    finish(panel)
    assert not panel.running and not captured and not panel._test['calls']['apply']


def test_completed_execution_hands_off_without_file_picker_and_keeps_new_draft(panel, monkeypatch):
    captured = setup_completion(panel, monkeypatch)
    assert panel.execute()
    panel._test['workspace']['payload']['draft'] = '下一条新草稿'
    panel._test['workspace']['revision']['draft'] += 1
    finish(panel)  # execute completes; only local verification is queued
    assert panel.running and not panel._test['calls']['apply']
    finish(panel)
    assert captured[0]['draft'] == '下一条新草稿'
    assert panel._test['calls']['apply'] == [{'verified': captured[0]}]


@pytest.mark.parametrize('change', ['source','records','stop','hide'])
def test_completion_never_overwrites_changed_source_or_ignores_takeover(panel, monkeypatch, change):
    captured = setup_completion(panel, monkeypatch)
    assert panel.execute()
    if change == 'source':
        panel._test['workspace']['payload']['source'] = {'path': 'new-source'}
    elif change == 'records':
        panel._test['workspace']['payload']['records'] = []
    elif change == 'stop':
        panel.stop()
    else:
        panel.hide()
    finish(panel)
    assert not panel.running and not captured and not panel._test['calls']['apply']


def test_restoring_completed_task_does_not_auto_deliver(panel, monkeypatch):
    setup_completion(panel, monkeypatch)
    monkeypatch.setattr(module.core, 'inspect', lambda root: view(root, 'complete'))
    assert panel.restore('completed-root')
    finish(panel)
    assert not panel.running and not panel._test['calls']['apply']


def test_draft_changed_during_auto_delivery_verification_is_preserved(panel, monkeypatch):
    setup_completion(panel, monkeypatch)
    assert panel.execute()
    finish(panel)
    run_worker(panel)
    panel._test['workspace']['payload']['draft'] = '后来输入的草稿'
    panel._test['workspace']['revision']['draft'] += 1
    panel.poll()
    assert not panel._test['calls']['apply']
    assert panel._test['workspace']['payload']['draft'] == '后来输入的草稿'
