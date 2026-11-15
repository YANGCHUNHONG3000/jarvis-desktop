import threading
import tkinter as tk

import pytest

from agent_service import openmaus_panel as ui

_refresh = ui.OpenMausPanel.refresh


@pytest.fixture(scope='module')
def tk_root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(monkeypatch, tmp_path, tk_root):
    monkeypatch.setattr(ui.OpenMausPanel, 'refresh', lambda self: None)
    panel = ui.OpenMausPanel(tk_root, base=tmp_path/'tasks', store=tmp_path/'skills',
                             jobs_root=tmp_path/'jobs')
    yield panel
    panel.running = False
    panel.close()


def _show(panel, actions=('test',), stages=None):
    panel.entry = {'entry_id': 'job-child', 'label': '成功 child', 'task_root': 'task', 'job_root': 'job'}
    panel.view = {
        'token': 'a'*64, 'task_root': 'task', 'job_root': 'job', 'instruction': '读取文档结构',
        'state': 'candidate', 'actions': list(actions),
        'candidate': {'manifest': {'name': '结构记录', 'version': 1},
                      'effect': '完整读取表格', 'test_plan': ['验证合并单元格']},
        'proposal': {'state': 'candidate', 'manifest': {'name': '结构记录', 'version': 1},
                     'stages': stages or {}, 'remaining_runs': 0},
    }
    panel.show()
    return panel.view


def _poll(panel):
    panel.window.after_cancel(panel.poll_id)
    panel.poll()


def test_detail_separates_model_plan_and_actual_gates(panel):
    view = _show(panel, ('test', 'review', 'activate_one'))
    view['offline_result'] = {'passed': False, 'checks': ['missing fixture']}
    panel.show()
    text = panel.detail.get('1.0', 'end')
    assert '原任务：读取文档结构' in text and '作用范围：完整读取表格' in text
    assert '模型建议的测试计划（不代表实际测试通过）' in text
    assert '实际本地测试：尚未通过' in text and 'missing fixture' in text
    assert str(panel.buttons['review']['state']) == 'disabled'
    assert str(panel.buttons['test']['state']) == 'normal'


@pytest.mark.parametrize('stages,expected', [
    ({}, False), ({'offline': False}, False), ({'offline': True}, True),
    ({'offline': {'passed': True}}, True), ({'offline': True, 'review': True}, False),
])
def test_review_requires_actual_offline_pass_and_missing_review(panel, stages, expected):
    _show(panel, ('review',), stages)
    assert ('review' in ui.allowed_actions(panel.view)) is expected
    assert (str(panel.buttons['review']['state']) == 'normal') is expected


def test_review_requires_real_reviewer_and_note_without_defaults(panel, monkeypatch):
    _show(panel, ('review',), {'offline': True})
    started = []
    monkeypatch.setattr(panel, 'start', lambda *args: started.append(args))
    panel.run('review')
    panel.reviewer.insert(0, 'Independent reviewer')
    panel.run('review')
    assert started == [] and '真实独立审阅人' in panel.status.get()
    panel.note.insert(0, 'Inspected implementation and independent evidence')
    panel.run('review')
    assert len(started) == 1


@pytest.mark.parametrize('action', [name for name, _ in ui.ACTIONS])
def test_explicit_action_pins_displayed_entry_token_and_stop_callback(panel, monkeypatch, action):
    _show(panel, (action,), {'offline': True})
    panel.reviewer.insert(0, 'Reviewer')
    panel.note.insert(0, 'Reviewed source and evidence')
    pending, calls = [], []
    monkeypatch.setattr(panel, 'start', lambda kind, work: pending.append((kind, work)))
    monkeypatch.setattr(ui.workbench, 'execute', lambda *args, **kwargs: calls.append((args, kwargs)))
    panel.run(action)
    panel.view['token'] = 'changed-after-click'
    panel.entry['entry_id'] = 'changed-after-click'
    pending[0][1]()
    args, kwargs = calls[0]
    assert args == ({'entry_id': 'job-child', 'label': '成功 child', 'task_root': 'task', 'job_root': 'job'},
                    action, 'a'*64, panel.base, panel.store, panel.jobs_root)
    assert kwargs['reviewer'] == 'Reviewer'
    if action in {'trial', 'resume'}:
        assert kwargs['stop']() is False
        panel.stop_event.set()
        assert kwargs['stop']() is True
    else:
        assert kwargs['stop'] is None


def test_external_busy_blocks_dispatch_stage_and_handoff(panel, monkeypatch):
    _show(panel, ('dispatch', 'test', 'handoff'))
    panel.external_busy = lambda: True
    calls = []
    monkeypatch.setattr(panel, 'start', lambda *args: calls.append(args))
    for action in ('dispatch', 'test', 'handoff'):
        panel.run(action)
    assert calls == []
    assert all(str(button['state']) == 'disabled' for button in panel.buttons.values())


def test_unknown_action_or_missing_token_cannot_execute(panel, monkeypatch):
    _show(panel, ('test', 'invented'))
    calls = []
    monkeypatch.setattr(panel, 'start', lambda *args: calls.append(args))
    panel.run('invented')
    panel.view['token'] = ''
    panel.run('test')
    assert calls == []


def test_error_clears_old_approval_and_preserves_entry(panel):
    _show(panel, ('dispatch', 'test'))
    panel.running, panel.kind = True, 'test'
    busy = []
    panel.on_busy = busy.append
    panel.messages.put(('test', None, 'openmaus_evidence_changed'))
    _poll(panel)
    assert not panel.running and busy == [False] and panel.entry['entry_id'] == 'job-child'
    assert panel.view is None and all(str(b['state']) == 'disabled' for b in panel.buttons.values())
    assert '旧审批已清除' in panel.status.get()


def test_list_keeps_parent_failure_and_success_child_separate_and_only_inspects(panel, monkeypatch):
    _show(panel)
    calls = []
    monkeypatch.setattr(panel, 'start', lambda kind, work: calls.append((kind, work)))
    monkeypatch.setattr(ui.workbench, 'inspect_entry', lambda *args: args[0])
    entries = [dict(panel.entry, entry_id='parent', label='父任务明确失败'), panel.entry.copy()]
    panel.messages.put(('list', entries, None))
    _poll(panel)
    assert panel.requests.current() == 1
    assert tuple(panel.requests['values']) == ('父任务明确失败', '成功 child')
    assert panel.view is None and calls[0][0] == 'inspect'
    assert calls[0][1]()['entry_id'] == 'job-child'


def test_refresh_is_read_only_and_selection_clears_stale_actions(panel, monkeypatch):
    _show(panel, ('dispatch',))
    panel.entries = [panel.entry]
    panel.requests.configure(values=['成功 child'])
    panel.requests.current(0)
    calls = []
    monkeypatch.setattr(panel, 'start', lambda kind, work: calls.append((kind, work)))
    panel.select_entry()
    assert panel.view is None and 'dispatch' not in ui.allowed_actions(panel.view)
    assert calls[0][0] == 'inspect'
    _refresh(panel)
    assert calls[-1][0] == 'list'


def test_inspect_and_trial_results_never_automatically_handoff(panel):
    view = _show(panel, ('handoff',))
    view['handoff_records'] = [{'path': 'owned.xlsx'}]
    calls = []
    panel.on_artifacts = calls.append
    for kind in ('inspect', 'trial', 'reconcile'):
        panel.messages.put((kind, view, None))
        _poll(panel)
    assert calls == []


def test_handoff_runs_on_ui_poll_and_callback_failure_remains_retryable(panel):
    view = _show(panel, ('handoff',))
    records = [{'path': 'owned.xlsx'}]
    view['handoff_records'] = records
    captured = []
    panel.on_artifacts = lambda value: captured.append((value, threading.get_ident()))
    panel.messages.put(('handoff', view, None))
    assert captured == []
    _poll(panel)
    assert captured == [(records, threading.get_ident())]
    assert '现有草稿保留' in panel.status.get()
    panel.on_artifacts = lambda _: (_ for _ in ()).throw(ValueError('callback error'))
    panel.messages.put(('handoff', view, None))
    _poll(panel)
    assert '交接或工作区保存未完成' in panel.status.get()
    assert str(panel.buttons['handoff']['state']) == 'normal'


def test_workspace_save_failure_never_claims_saved_or_handoff_success(panel):
    view = _show(panel, ('handoff',))
    view['handoff_records'] = [{'path': 'owned.xlsx'}]
    panel.on_artifacts = lambda _: (_ for _ in ()).throw(ValueError('openmaus_workspace_save_failed'))
    panel.messages.put(('handoff', view, None))
    _poll(panel)
    message = panel.status.get()
    assert message == '成果文件保留；交接或工作区保存未完成，当前草稿保留。可重试交接或在主界面保存。'
    assert '成果已保存' not in message and '成果已接入' not in message
    assert str(panel.buttons['handoff']['state']) == 'normal'


def test_external_busy_after_handoff_work_prevents_ui_source_change(panel):
    view = _show(panel, ('handoff',))
    view['handoff_records'] = [{'path': 'owned.xlsx'}]
    calls = []
    panel.on_artifacts = calls.append
    panel.external_busy = lambda: True
    panel.messages.put(('handoff', view, None))
    _poll(panel)
    assert calls == [] and '主界面正忙' in panel.status.get()


@pytest.mark.parametrize('kind,expected_stop', [('trial', True), ('resume', True), ('dispatch', False), ('test', False)])
def test_close_busy_only_requests_stop_for_native_trial(panel, kind, expected_stop):
    panel.running, panel.kind = True, kind
    panel.close()
    assert not panel.closed and panel.window.winfo_exists()
    assert panel.stop_event.is_set() is expected_stop


def test_worker_error_is_queued_and_sanitized_without_ui_thread_access(panel, monkeypatch):
    class ImmediateThread:
        def __init__(self, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(ui.threading, 'Thread', ImmediateThread)
    busy = []
    panel.on_busy = busy.append
    panel.start('test', lambda: (_ for _ in ()).throw(ValueError('private path C:/unsafe text')))
    assert panel.running and busy == [True]
    assert panel.messages.get_nowait() == ('test', None, 'openmaus_operation_failed')


@pytest.mark.parametrize('state,expected', [
    ('queued', '待审任务，尚未分派隔离研发'),
    ('returned_for_review', '模型候选已返回，等待审阅与实际验证'),
    ('needs_reconciliation', '已有原任务，等待只读核对'),
    ('original_rejected', '原研发任务已拒绝，失败记录保留'),
    ('blocked', '已阻断，原记录保留'),
])
def test_workbench_states_are_explicit_chinese(panel, state, expected):
    view = _show(panel)
    view['state'] = state
    panel.show()
    assert '状态：' + expected in panel.detail.get('1.0', 'end')


@pytest.mark.parametrize('state,expected', [
    ('reconciled_completed', '只读核对成功'),
    ('reconciled_failed', '原失败已核实并保留'),
    ('blocked', '只读核对受阻'),
])
def test_reconciliation_result_reason_and_status_remain_visible(panel, state, expected):
    view = _show(panel)
    view['reconciliation'] = {'state': state, 'reason': '原task及账本证据核对说明',
                              'reason_code': 'fixed_reconciliation_reason',
                              'next_action': '保留原记录，不重新派发', 'api_calls': 0}
    panel.messages.put(('reconcile', view, None))
    _poll(panel)
    assert expected in panel.status.get()
    text = panel.detail.get('1.0', 'end')
    assert expected in text and '核对说明：原task及账本证据核对说明' in text
    assert 'fixed_reconciliation_reason' in text and '本次只读核对模型调用：0' in text
    assert '后续操作：保留原记录，不重新派发' in text


def test_dispatch_result_moves_selection_and_future_approval_to_new_job(panel, monkeypatch):
    view = _show(panel, ('admit',))
    panel.entry = {'entry_id': 'old-gap', 'task_root': 'task', 'job_root': None, 'label': '旧缺口'}
    panel.entries = [panel.entry.copy()]
    new_entry = {'entry_id': 'new-job', 'task_root': 'task', 'job_root': 'new-root', 'label': '新隔离任务'}
    view.update(entry=new_entry, job_root='new-root', token='new-token')
    panel.messages.put(('dispatch', view, None))
    _poll(panel)
    assert panel.entry == new_entry
    assert panel.entries[panel.requests.current()] == new_entry
    assert panel.requests.get() == '新隔离任务'
    pending, calls = [], []
    monkeypatch.setattr(panel, 'start', lambda kind, work: pending.append(work))
    monkeypatch.setattr(ui.workbench, 'execute', lambda *args, **kwargs: calls.append(args))
    panel.run('admit')
    pending[0]()
    assert calls[0][:3] == (new_entry, 'admit', 'new-token')


def test_returned_entry_updates_existing_list_row_without_duplication(panel):
    view = _show(panel)
    panel.entries = [panel.entry.copy()]
    view['entry'] = {**panel.entry, 'label': '重新核验后的任务'}
    panel.messages.put(('inspect', view, None))
    _poll(panel)
    assert len(panel.entries) == 1
    assert panel.requests.get() == '重新核验后的任务'
