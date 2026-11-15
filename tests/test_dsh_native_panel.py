"""GUI lifecycle, immutable task handoff and draft safety, without paid calls."""
from pathlib import Path
import threading
import tkinter as tk

import pytest

from agent_service import dsh_native_panel as ui


class DeferredThread:
    pending = []
    def __init__(self, *, target, **kwargs):
        self.target = target
    def start(self):
        self.pending.append(self.target)


class Store:
    def __init__(self, base):
        self.base = base
        self.calls, self.tasks = [], {}
        self.scopes = []
        self.source_kinds = []
    def prepare(self, task, source_run=None, input_paths=None, scope=None, source_kind='completed'):
        self.calls.append(('prepare', task, source_run, input_paths))
        self.scopes.append(scope)
        self.source_kinds.append(source_kind)
        task_id = str(len(self.tasks) + 1)
        record = dict(id=task_id, task=task, status='prepared', artifacts=[],
                      run_root=str(self.base / task_id / 'run'))
        self.tasks[task_id] = record
        return dict(record)
    def execute(self, task_id, stop_event=None):
        self.calls.append(('execute', task_id))
        record = self.tasks[task_id]
        record.update(status='execution_completed', artifacts=[
            {'path': str(self.base / 'output.md'), 'sha256': 'a' * 64, 'size': 4}])
        return dict(record)
    def inspect(self, task_id):
        self.calls.append(('inspect', task_id))
        return dict(self.tasks[task_id])
    def list_tasks(self):
        return list(self.tasks.values())[::-1]


@pytest.fixture(scope='module')
def root():
    root = tk.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(root, tmp_path, monkeypatch):
    monkeypatch.setattr(ui.threading, 'Thread', DeferredThread)
    DeferredThread.pending = []
    p = ui.NativeDSHPanel(root, store=Store(tmp_path))
    p.window.withdraw()
    yield p
    while DeferredThread.pending:
        finish(p)
    p.close()


def finish(panel):
    DeferredThread.pending.pop(0)()
    panel.window.after_cancel(panel.poll_id)
    panel.poll()


def test_capture_source_adoption_preserves_draft_and_clears_action_scope(panel, monkeypatch, tmp_path):
    from agent_service import dsh_native_capture_source as capture
    panel.draft.adopt('新草稿，不能被历史指令覆盖')
    source = tmp_path / 'original' / 'run'
    panel.record = {'status': 'failed', 'id': 'old', 'run_root': str(source),
                    'agent_desktop_scope': {'schema': 1},
                    'agent_desktop_resume': {'source': str(tmp_path / 'parent' / 'run')}}
    calls = []
    artifact = {'path': str(tmp_path / 'captures.json'), 'sha256': 'a' * 64, 'size': 20}
    def export(runs, target):
        calls.append((runs, target))
        return {'bundle_path': str(tmp_path / 'manifest.json'), 'artifacts': [artifact]}
    monkeypatch.setattr(capture, 'prepare_capture_source', export)
    panel.scope_controls.sites.set('https://www.python.org/')
    assert panel.carry_capture()
    finish(panel)
    assert calls[0][0] == [tmp_path / 'parent' / 'run', source]
    assert panel.source_kind == 'verified_capture'
    assert panel.source_run == tmp_path / 'manifest.json'
    assert panel.source_artifacts == [artifact]
    assert panel.draft.snapshot()['text'] == '新草稿，不能被历史指令覆盖'
    assert panel.record['status'] == 'failed' and not panel.store.calls
    assert not panel.scope_controls.sites.get()


def test_capture_source_restart_revalidates_without_dispatch(panel, root, monkeypatch, tmp_path):
    from agent_service import dsh_native_capture_source as capture
    manifest = tmp_path / 'manifest.json'
    panel.source_run, panel.source_kind = manifest, 'verified_capture'
    panel.draft.adopt('保留的新指令')
    assert panel.save()
    panel.close()
    calls = []
    artifact = {'path': str(tmp_path / 'captures.json'), 'sha256': 'b' * 64, 'size': 20}
    def inspect(path):
        calls.append(path)
        return {'artifacts': [artifact]}
    monkeypatch.setattr(capture, 'inspect_capture_bundle', inspect)
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    assert restored.running and not calls
    finish(restored)
    assert calls == [manifest] and restored.source_artifacts == [artifact]
    assert restored.draft.snapshot()['text'] == '保留的新指令'
    assert restored.source_kind == 'verified_capture' and not restored.store.calls
    restored.close()


def test_capture_verification_failure_keeps_original_and_new_draft(panel, monkeypatch):
    from agent_service import dsh_native_capture_source as capture
    panel.draft.adopt('新草稿')
    panel.record = {'status': 'failed', 'id': 'old', 'run_root': 'old/run', 'agent_desktop_scope': {'schema': 1}}
    monkeypatch.setattr(capture, 'prepare_capture_source', lambda *a: (_ for _ in ()).throw(ValueError('native_capture_unknown')))
    assert panel.carry_capture()
    finish(panel)
    assert panel.source_run is None and panel.record['status'] == 'failed'
    assert panel.draft.snapshot()['text'] == '新草稿' and not panel.store.calls
    assert 'native_capture_unknown' in panel.status.get()


def test_web_interaction_missing_site_refuses_before_worker(panel):
    panel.draft.adopt('Search getting started')
    panel.scope_controls.web_interaction.set(True)
    assert panel.start() is False
    assert not panel.store.calls and not DeferredThread.pending
    assert '公开搜索' in panel.status.get()


def test_web_interaction_optin_frozen_then_cleared(panel, monkeypatch):
    from agent_service import dsh_native_scope as cap
    panel.draft.adopt('Search getting started')
    panel.scope_controls.sites.set('https://www.python.org/')
    panel.scope_controls.web_interaction.set(True)
    captured=[]
    def prepare(task, **choice):
        captured.append((task,choice))
        return {'web_interaction': True}
    monkeypatch.setattr(cap,'prepare_scope',prepare)
    assert panel.start()
    assert not panel.scope_controls.web_interaction.get()
    finish(panel)
    assert captured==[('Search getting started',{'sites':'https://www.python.org/','windows':[],'web_interaction':True})]
    assert panel.store.scopes[-1]=={'web_interaction':True}


def test_new_main_handoff_clears_previous_web_permission(panel):
    panel.scope_controls.sites.set('https://www.python.org/')
    panel.scope_controls.web_interaction.set(True)
    assert panel.offer_handoff('A new task',input_paths=[])=='adopted'
    assert not panel.scope_controls.web_interaction.get()
    assert panel.scope_controls.sites.get()==''
    assert not panel.store.calls


def begin_handoff_refresh(panel):
    panel.window.after_cancel(panel.handoff_refresh_id)
    return panel._refresh_handoff_windows(panel.handoff['ticket'], panel.handoff['source'])


def test_main_handoff_refreshes_candidates_without_selecting_or_dispatch(panel, monkeypatch, tmp_path):
    from agent_service import dsh_native_scope as cap
    windows = [{'hwnd': 42, 'title': '本次资源管理器', 'profile': 'explorer'}]
    calls = []
    def discover(*, stop):
        calls.append(stop())
        return windows
    monkeypatch.setattr(cap, 'discover_windows', discover)
    source = tmp_path / 'f9c' / 'run'
    panel.source_run = source
    panel.office_scope = {'old': 'permission'}
    assert panel.offer_handoff('使用成果核对当前文件') == 'adopted'
    assert panel.handoff_refresh_id is not None and not calls
    assert begin_handoff_refresh(panel)
    finish(panel)
    assert calls == [False] and panel.scope_controls.available == windows
    assert panel.scope_controls.selection() == {'sites': '', 'windows': []}
    assert panel.office_scope is None and panel.source_run == source
    assert panel.agent_desktop_controls.selection() is None
    assert not panel.store.calls


@pytest.mark.parametrize('change', ['draft', 'source', 'stop', 'context'])
def test_handoff_refresh_discards_result_after_change(panel, monkeypatch, tmp_path, change):
    from agent_service import dsh_native_scope as cap
    monkeypatch.setattr(cap, 'discover_windows', lambda **kwargs:
                        [{'hwnd': 42, 'title': '过期', 'profile': 'explorer'}])
    assert panel.offer_handoff('新任务') == 'adopted'
    assert begin_handoff_refresh(panel)
    if change == 'draft':
        panel.draft.adopt('已改草稿')
    elif change == 'source':
        panel.source_run = tmp_path / 'changed'
    elif change == 'context':
        panel.handoff_is_current = lambda context: False
    else:
        panel.stop()
    finish(panel)
    assert panel.scope_controls.available == [] and not panel.store.calls


@pytest.mark.parametrize('change', ['busy', 'draft', 'closing', 'save_error'])
def test_handoff_refresh_skips_ineligible_idle_callback(panel, change):
    assert panel.offer_handoff('新任务') == 'adopted'
    if change == 'busy':
        panel.busy = lambda: True
    elif change == 'draft':
        panel.draft.adopt('新草稿')
    else:
        setattr(panel, change, True)
    assert not begin_handoff_refresh(panel)
    assert not DeferredThread.pending and not panel.store.calls
    panel.busy = lambda: False
    panel.closing = panel.save_error = False


def test_conflicting_handoff_does_not_schedule_window_refresh(panel):
    panel.draft.adopt('保留的旧草稿')
    assert panel.offer_handoff('新任务') == 'conflict'
    assert panel.handoff_refresh_id is None and not DeferredThread.pending


def test_close_cancels_pending_handoff_refresh(panel):
    assert panel.offer_handoff('新任务') == 'adopted'
    panel.close()
    assert panel.closed and panel.handoff_refresh_id is None
    assert not DeferredThread.pending and not panel.store.calls


def test_web_permission_not_restored_from_ui_state(panel,root):
    panel.scope_controls.sites.set('https://www.python.org/')
    panel.scope_controls.web_interaction.set(True)
    panel.save();panel.close()
    reopened=ui.NativeDSHPanel(root,store=panel.store)
    reopened.window.withdraw()
    assert not reopened.scope_controls.web_interaction.get()
    assert reopened.scope_controls.sites.get()==''
    assert not reopened.store.calls
    reopened.close()


def test_open_does_not_execute_or_pay(panel):
    assert not panel.running and not panel.store.calls
    assert not DeferredThread.pending


def test_success_transfers_whole_batch_without_file_picker(panel):
    panel.draft.adopt('整理资料')
    assert panel.start()
    finish(panel)
    assert panel.draft.snapshot()['text'] == ''
    assert panel.source_run == Path(panel.record['run_root'])
    panel.draft.adopt('使用上一成果编制清单')
    panel.start()
    finish(panel)
    assert panel.store.calls[2][2] == Path(panel.store.tasks['1']['run_root'])


def test_new_draft_survives_late_completion(panel):
    panel.draft.adopt('第一条')
    panel.start()
    panel.draft.adopt('第二条尚未提交')
    finish(panel)
    assert panel.draft.snapshot()['text'] == '第二条尚未提交'


def test_retyped_identical_draft_not_cleared(panel):
    panel.draft.adopt('第一条')
    panel.start()
    panel.text.replace('1.0', 'end-1c', '第一条')
    finish(panel)
    assert panel.draft.snapshot()['text'] == '第一条'


def test_restart_only_inspects_and_preserves_draft_and_source(panel, root):
    panel.draft.adopt('第一条')
    panel.start()
    finish(panel)
    panel.draft.adopt('重启后继续写的新草稿')
    panel.save()
    source = panel.source_run
    store = panel.store
    panel.close()
    before = list(store.calls)
    p = ui.NativeDSHPanel(root, store=store)
    p.window.withdraw()
    finish(p)
    assert store.calls == before + [('inspect', '1')]
    assert p.source_run == source
    assert p.draft.snapshot()['text'] == '重启后继续写的新草稿'
    p.close()


def test_running_refuses_second_start_and_source_clear(panel):
    panel.draft.adopt('第一条')
    panel.source_run = Path('C:/source')
    assert panel.start()
    assert not panel.start()
    panel.clear_source()
    assert panel.source_run == Path('C:/source')
    assert len(DeferredThread.pending) == 1


def test_external_busy_refuses_start(panel):
    panel.busy = lambda: True
    panel.draft.adopt('任务')
    assert not panel.start() and not DeferredThread.pending


def test_close_waits_for_owned_worker_and_signals_stop(panel):
    panel.draft.adopt('任务')
    panel.start()
    panel.close()
    assert panel.closing and not panel.closed and panel.stop_event.is_set()
    finish(panel)
    assert panel.closed


def test_ui_state_conflict_blocks_submit_without_overwriting(panel):
    panel.draft.adopt('旧窗口草稿')
    assert panel.save()
    replacement = b'{"schema":1,"draft":"another window"}'
    panel.state_path.write_bytes(replacement)
    assert not panel.start()
    assert panel.state_path.read_bytes() == replacement
    assert not DeferredThread.pending and panel.save_error


def test_failed_verification_does_not_carry_or_clear(panel, monkeypatch):
    panel.draft.adopt('任务')
    def fail(task_id, stop_event=None):
        return dict(panel.store.tasks[task_id], status='validation_failed', error='native_task_bytes_changed')
    monkeypatch.setattr(panel.store, 'execute', fail)
    panel.start()
    finish(panel)
    assert panel.source_run is None
    assert panel.draft.snapshot()['text'] == '任务'
    assert 'native_task_bytes_changed' in panel.detail.get('1.0', 'end')


def test_history_selection_does_not_overwrite_draft_or_dispatch(panel):
    panel.draft.adopt('第一条')
    panel.start()
    finish(panel)
    panel.draft.adopt('尚未提交的新草稿')
    panel.history.current(0)
    panel.select_history()
    finish(panel)
    assert panel.store.calls[-1] == ('inspect', '1')
    assert panel.draft.snapshot()['text'] == '尚未提交的新草稿'


def test_prepare_failure_is_visible_without_sensitive_exception(panel, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('secret credential contents')
    monkeypatch.setattr(panel.store, 'prepare', fail)
    panel.draft.adopt('任务')
    panel.start()
    finish(panel)
    assert 'RuntimeError' in panel.status.get() and 'secret' not in panel.status.get()
    assert panel.draft.snapshot()['text'] == '任务'


def test_answer_and_incomplete_work_are_visible_as_plain_text(panel):
    panel._show({'id': 'answer', 'task': '读取后说明', 'status': 'execution_completed',
                 'artifacts': [], 'final_text': '已读取；网页提交未完成。<script>不会执行</script>',
                 'parent_failure_preserved': True})
    detail = panel.detail.get('1.0', 'end')
    assert '网页提交未完成' in detail and '<script>' in detail
    assert '原任务失败记录保留' in detail


def test_abandoned_state_temp_does_not_block_new_draft(panel):
    panel.store.base.mkdir(parents=True, exist_ok=True)
    stale = panel.store.base / 'ui-state.new'
    stale.write_bytes(b'abandoned previous write')
    panel.draft.adopt('新草稿')
    assert panel.save()
    assert stale.read_bytes() == b'abandoned previous write'


def test_close_preserves_unsaved_draft_on_state_conflict(panel):
    panel.draft.adopt('未保存草稿')
    panel.save()
    panel.state_path.write_bytes(b'changed elsewhere')
    panel.draft.adopt('仍要保留的新内容')
    panel.close()
    assert not panel.closed
    assert panel.draft.snapshot()['text'] == '仍要保留的新内容'


def test_public_sites_inferred_without_tools_or_execution(panel):
    panel.draft.adopt('读取 https://www.7-zip.org/，再看 https://www.7-zip.org/；不要打开 http://localhost')
    panel.scope_controls.infer_sites()
    assert panel.scope_controls.sites.get() == 'https://www.7-zip.org/'
    assert not panel.store.calls and not DeferredThread.pending


def test_selected_scope_is_frozen_and_not_carried_to_next_goal(panel, monkeypatch):
    from agent_service import dsh_native_scope
    seen = []
    def approve(task, sites, windows):
        seen.append((task, sites, windows))
        return {'approval': task, 'sites': sites, 'windows': windows}
    monkeypatch.setattr(dsh_native_scope, 'prepare_scope', approve)
    original = {'title': '成果目录', 'profile': 'explorer', 'hwnd': 123, 'pid': 9}
    panel.scope_controls.set_windows([original])
    panel.scope_controls.windows.selection_set(0)
    panel.scope_controls.sites.set('https://www.7-zip.org/')
    panel.draft.adopt('第一条')
    assert panel.start()
    original['hwnd'] = 456
    panel.draft.adopt('第二条')
    finish(panel)
    assert seen == [('第一条', 'https://www.7-zip.org/', [{'title': '成果目录', 'profile': 'explorer', 'hwnd': 123, 'pid': 9}])]
    assert panel.scope_controls.selection() == {'sites': '', 'windows': []}
    panel.start()
    finish(panel)
    assert panel.store.scopes[-1] is None and len(seen) == 1


def test_scope_not_persisted_or_implicitly_approved_on_restart(panel, root):
    panel.scope_controls.set_windows([{'title': '任意窗口', 'profile': 'explorer'}])
    panel.scope_controls.windows.selection_set(0)
    panel.scope_controls.sites.set('https://www.7-zip.org/')
    panel.draft.adopt('下次继续')
    panel.close()
    p = ui.NativeDSHPanel(root, store=panel.store)
    p.window.withdraw()
    assert p.scope_controls.selection() == {'sites': '', 'windows': []}
    assert p.draft.snapshot()['text'] == '下次继续' and not p.store.calls
    p.close()


def test_three_window_selection_stops_before_worker(panel):
    panel.scope_controls.set_windows([{'title': str(i), 'profile': 'explorer'} for i in range(3)])
    panel.scope_controls.windows.selection_set(0, 2)
    panel.draft.adopt('任务')
    assert not panel.start() and not DeferredThread.pending
    assert '两个窗口' in panel.status.get()


def test_refresh_windows_only_reads_and_resets_stale_choice(panel, monkeypatch):
    from agent_service import dsh_native_scope
    monkeypatch.setattr(dsh_native_scope, 'discover_windows', lambda stop: [{'title': '新窗口', 'profile': 'explorer'}])
    panel.scope_controls.set_windows([{'title': '旧窗口', 'profile': 'explorer'}])
    panel.scope_controls.windows.selection_set(0)
    panel.refresh_windows()
    finish(panel)
    assert panel.scope_controls.selection()['windows'] == []
    assert panel.scope_controls.available[0]['title'] == '新窗口'
    assert not panel.store.calls


def test_main_handoff_stages_without_dispatch_and_drops_old_scope(panel):
    panel.scope_controls.sites.set('https://www.7-zip.org/')
    panel.scope_controls.set_windows([{'title': '旧窗口', 'profile': 'explorer'}])
    panel.scope_controls.windows.selection_set(0)
    assert panel.offer_handoff('主界面新任务', input_paths=[Path('C:/eligible.txt')]) == 'adopted'
    assert panel.draft.snapshot()['text'] == '主界面新任务'
    assert panel.inputs == [Path('C:/eligible.txt')]
    assert panel.scope_controls.selection() == {'sites': '', 'windows': []}
    assert not panel.store.calls and not DeferredThread.pending


def test_main_handoff_conflict_retains_native_draft_until_explicit_choice(panel):
    panel.draft.adopt('已存的 DSH 草稿')
    panel.save()
    assert panel.offer_handoff('主界面任务') == 'conflict'
    assert panel.draft.snapshot()['text'] == '已存的 DSH 草稿'
    assert '主界面任务' in panel.handoff_preview.get('1.0', 'end')
    assert not panel.start() and not DeferredThread.pending
    assert panel.retain_handoff()
    assert panel.draft.snapshot()['text'] == '已存的 DSH 草稿'
    assert panel.pending_handoff is None


def test_explicit_adoption_preserves_displaced_latest_draft_on_restart(panel, root):
    panel.draft.adopt('旧草稿')
    assert panel.offer_handoff('主界面任务') == 'conflict'
    panel.draft.adopt('冲突期间继续写的草稿')
    assert panel.adopt_handoff()
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    assert restored.draft.snapshot()['text'] == '主界面任务'
    assert '冲突期间继续写的草稿' in restored.handoff_preview.get('1.0', 'end')
    assert not panel.store.calls
    restored.close()


def test_incoming_inputs_require_explicit_replacement_of_native_source(panel):
    panel.source_run = Path('C:/verified/run')
    assert panel.offer_handoff('新任务', input_paths=[]) == 'conflict'
    assert panel.source_run == Path('C:/verified/run')
    panel.retain_handoff()
    assert panel.offer_handoff('新任务', input_paths=None) == 'adopted'
    assert panel.source_run == Path('C:/verified/run')


def test_main_callbacks_use_actual_ticket_and_inspected_success_once(panel):
    from agent_service.instruction_draft import InstructionDraft
    main_text = tk.Text(panel.window)
    main = InstructionDraft(main_text)
    context = main.adopt('提交任务')
    submitted, completed = [], []
    panel.on_submitted = lambda ticket, ctx: submitted.append((ticket, ctx))
    def done(ticket, record, ctx):
        completed.append((ticket, record, ctx))
        main.complete(ctx)
    panel.on_completed = done
    assert panel.offer_handoff('提交任务', context=context) == 'adopted'
    native_ticket = panel.draft.snapshot()
    assert panel.start() and not panel.start()
    main.adopt('主界面较新草稿')
    panel.draft.adopt('DSH 较新草稿')
    finish(panel)
    assert submitted == [(native_ticket, context)]
    assert len(completed) == 1 and completed[0][0] == native_ticket
    assert completed[0][1]['artifacts'][0]['sha256'] == 'a' * 64
    assert main.snapshot()['text'] == '主界面较新草稿'
    assert panel.draft.snapshot()['text'] == 'DSH 较新草稿'
    panel.inspect_current()
    finish(panel)
    assert len(completed) == 1 and len(submitted) == 1
    main.close()


def test_native_edited_handoff_does_not_claim_main_submission_identity(panel):
    calls = []
    panel.on_submitted = lambda ticket, context: calls.append(context)
    panel.offer_handoff('来自主界面', context={'revision': 4, 'text': '来自主界面'})
    panel.text.replace('1.0', 'end-1c', '来自主界面')
    panel.start()
    finish(panel)
    assert calls == [None]


def test_main_completion_not_called_on_failed_validation(panel, monkeypatch):
    calls = []
    panel.on_completed = lambda *args: calls.append(args)
    monkeypatch.setattr(panel.store, 'execute', lambda task_id, **kwargs:
                        dict(panel.store.tasks[task_id], status='validation_failed'))
    panel.offer_handoff('主界面任务', context={'id': 'main'})
    panel.start()
    finish(panel)
    assert not calls and panel.draft.snapshot()['text'] == '主界面任务'


@pytest.mark.parametrize('stale', [False, True])
def test_startup_inspection_queues_one_handoff_without_dispatch(panel, root, stale):
    panel.draft.adopt('原任务')
    panel.start()
    finish(panel)
    panel.close()
    current = [True]
    restored = ui.NativeDSHPanel(root, store=panel.store, handoff_is_current=lambda ctx: current[0])
    restored.window.withdraw()
    before = list(panel.store.calls)
    assert restored.offer_handoff('主界面任务', context={'id': 1}) == 'queued'
    assert restored.offer_handoff('第二次请求') == 'busy'
    current[0] = not stale
    finish(restored)
    assert panel.store.calls == before + [('inspect', '1')]
    assert restored.draft.snapshot()['text'] == ('' if stale else '主界面任务')
    assert not DeferredThread.pending
    restored.close()


def test_pending_handoff_rechecks_main_revision_before_explicit_adoption(panel):
    current = [True]
    panel.handoff_is_current = lambda ctx: current[0]
    panel.draft.adopt('DSH 草稿')
    assert panel.offer_handoff('主界面旧任务', context={'id': 1}) == 'conflict'
    current[0] = False
    assert not panel.adopt_handoff()
    assert panel.draft.snapshot()['text'] == 'DSH 草稿'
    assert not DeferredThread.pending


def test_real_execution_busy_does_not_accept_pending_handoff(panel):
    panel.draft.adopt('运行任务')
    panel.start()
    assert panel.offer_handoff('另一个任务') == 'busy'
    assert panel.deferred_handoff is None and panel.pending_handoff is None
    finish(panel)


@pytest.mark.parametrize('state', ['matching', 'other_source', 'invalid_record'])
def test_readonly_child_retains_matching_inspected_source_names_without_permission(panel, state):
    source = panel.store.base / 'failed-parent/run'
    artifact = {'path': str(panel.store.base/'failed-parent/workspace/outputs/options.json'),
                'sha256': 'b'*64, 'size': 14}
    panel.source_run=source;panel.source_kind='verified_partial';panel.source_artifacts=[]
    panel.record={'id':'child','run_root':str(panel.store.base/'child/run'),
        'status':'validation_failed' if state=='invalid_record' else 'execution_completed',
        'source_run':str(source if state!='other_source' else panel.store.base/'other/run'),
        'source_kind':'verified_partial','source_artifacts':[artifact],'artifacts':[]}
    panel._source_text()
    assert panel.source_artifacts==([artifact] if state=='matching' else [])
    assert ('options.json' in panel.source_label.get())==(state=='matching')
    assert panel.source_kind=='verified_partial' and panel.office_scope is None
    assert panel.store.calls==[]


def test_verified_source_summary_emitted_without_body(panel):
    summaries = []
    panel.on_source_changed = summaries.append
    panel.draft.adopt('任务')
    panel.start()
    finish(panel)
    assert summaries[-1]['verified']
    assert summaries[-1]['source_run'] == panel.record['run_root']
    assert summaries[-1]['artifacts'] == panel.record['artifacts']
    assert set(summaries[-1]) == {'verified', 'source_run', 'input_paths', 'artifacts', 'source_kind'}
    panel.clear_source()
    assert summaries[-1] == {'source_run': None, 'input_paths': [], 'artifacts': [], 'verified': False,
                             'source_kind': 'completed'}


def test_callback_failure_does_not_replay_or_break_poll(panel):
    def fail(*args):
        raise RuntimeError('callback failed')
    panel.on_submitted = panel.on_completed = fail
    panel.offer_handoff('主界面任务')
    assert panel.start()
    finish(panel)
    assert [call[0] for call in panel.store.calls] == ['prepare', 'execute']
    assert not panel.running and panel.draft.snapshot()['text'] == ''


@pytest.mark.parametrize('change_source', ['replace_inputs', 'clear_inputs', 'clear_run'])
def test_native_source_change_does_not_claim_main_submission_identity(panel, change_source):
    calls = []
    panel.on_submitted = lambda ticket, context: calls.append(context)
    if change_source == 'clear_run':
        panel.source_run = Path('C:/verified/run')
        assert panel.offer_handoff('主界面任务', context={'request': 'A'}) == 'adopted'
        panel.clear_source()
    else:
        assert panel.offer_handoff('主界面任务', input_paths=['C:/A.csv'], context={'request': 'A'}) == 'adopted'
        if change_source == 'replace_inputs':
            panel.inputs = [Path('C:/B.csv')]
        else:
            panel.clear_source()
    assert panel.start()
    finish(panel)
    assert calls == [None]


def test_oversized_handoff_rejected_without_mutating_draft_source_or_backup(panel):
    panel.draft.adopt('当前原生草稿')
    panel.handoff_backup = '旧' * 32000
    panel.inputs = [Path('C:/existing.csv')]
    panel.scope_controls.sites.set('https://www.7-zip.org/')
    assert panel.save()
    before = panel.state_path.read_bytes()
    ticket = panel.draft.snapshot()
    assert panel.offer_handoff('新' * 2000, input_paths=[]) == 'conflict'
    assert not panel.adopt_handoff()
    assert panel.draft.snapshot() == ticket
    assert panel.inputs == [Path('C:/existing.csv')] and panel.source_run is None
    assert panel.handoff_backup == '旧' * 32000
    assert panel.scope_controls.sites.get() == 'https://www.7-zip.org/'
    assert panel.state_path.read_bytes() == before
    assert '超过记录容量' in panel.status.get()
    assert not panel.store.calls and not DeferredThread.pending


def test_oversized_autosave_preserves_readable_previous_state(panel):
    panel.draft.adopt('已保存草稿')
    assert panel.save()
    before = panel.state_path.read_bytes()
    panel.draft.adopt('新' * 34000)
    assert not panel.save()
    assert panel.state_path.read_bytes() == before
    panel.draft.adopt('可保存的新草稿')
    assert panel.save()


def test_partial_artifacts_need_explicit_reverified_handoff_and_new_task(panel, monkeypatch, root):
    partial = [{'path': str(panel.store.base / 'partial.md'), 'sha256': 'b' * 64, 'size': 9}]
    original_execute = panel.store.execute
    def fail_with_artifacts(task_id, **kwargs):
        result = dict(panel.store.tasks[task_id], status='failed', partial_verified=True,
                      partial_artifacts=partial, artifacts=[])
        panel.store.tasks[task_id] = result
        return dict(result)
    monkeypatch.setattr(panel.store, 'execute', fail_with_artifacts)
    panel.source_run = Path('C:/old/run')
    panel.draft.adopt('原任务')
    panel.start()
    finish(panel)
    assert panel.source_run == Path('C:/old/run') and panel.source_kind == 'completed'
    assert panel.draft.snapshot()['text'] == '原任务' and panel.record['status'] == 'failed'
    panel.draft.adopt('只用已完成文件的新任务')
    seen = []
    monkeypatch.setattr(ui, 'inspect_partial_outputs', lambda path: seen.append(path) or partial)
    panel.scope_controls.sites.set('https://www.7-zip.org/')
    assert panel.carry_partial()
    finish(panel)
    assert seen == [Path(panel.record['run_root'])]
    assert panel.source_run == Path(panel.record['run_root']) and panel.source_kind == 'verified_partial'
    assert panel.scope_controls.selection() == {'sites': '', 'windows': []}
    panel.close()
    before = list(panel.store.calls)
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    finish(restored)
    assert panel.store.calls == before + [('inspect', '1')]
    assert restored.source_kind == 'verified_partial'
    assert restored.draft.snapshot()['text'] == '只用已完成文件的新任务'
    monkeypatch.setattr(restored.store, 'execute', original_execute)
    assert restored.start()
    finish(restored)
    assert restored.store.source_kinds[-1] == 'verified_partial'
    assert restored.store.tasks['1']['status'] == 'failed'
    restored.close()


def test_partial_handoff_revalidation_failure_does_not_change_source_or_dispatch(panel, monkeypatch):
    panel.record = {'id': 'bad', 'status': 'failed', 'partial_verified': True, 'run_root': 'C:/bad/run'}
    panel.source_run = Path('C:/original/run')
    def reject(path):
        raise ValueError('native_task_tool_not_successful')
    monkeypatch.setattr(ui, 'inspect_partial_outputs', reject)
    assert panel.carry_partial()
    finish(panel)
    assert panel.source_run == Path('C:/original/run') and panel.source_kind == 'completed'
    assert not panel.store.calls and 'native_task_tool_not_successful' in panel.status.get()
    panel.record['partial_verified'] = False
    assert not panel.carry_partial()


def office_selection(panel):
    panel.draft.adopt('修改指定办公位置')
    controls = panel.office_controls
    controls.ticket, controls.anchor = panel.draft.snapshot(), controls.binding()
    panel.office_scope = {'approved_office': 'original-records-and-ranges'}
    return controls


def test_office_submission_passes_original_approval_and_review_without_inheritance(panel, monkeypatch):
    controls = office_selection(panel)
    approved = dict(panel.office_scope)
    seen = []
    original_prepare, original_execute = panel.store.prepare, panel.store.execute
    def prepare(task, **kwargs):
        seen.append(('prepare', kwargs.pop('office_scope')))
        return original_prepare(task, **kwargs)
    def execute(task_id, **kwargs):
        seen.append(('review', kwargs.pop('review')))
        return original_execute(task_id, **kwargs)
    monkeypatch.setattr(panel.store, 'prepare', prepare)
    monkeypatch.setattr(panel.store, 'execute', execute)
    assert panel.start()
    assert panel.office_scope is None and controls.ticket is None
    panel.draft.adopt('新的草稿')
    finish(panel)
    assert seen == [('prepare', approved), ('review', panel._request_review)]
    assert panel.draft.snapshot()['text'] == '新的草稿'
    assert panel.office_scope is None


@pytest.mark.parametrize('changed', ['draft', 'source'])
def test_office_scope_cannot_outlive_draft_or_source(panel, changed):
    office_selection(panel)
    if changed == 'draft':
        panel.draft.adopt('新指令')
    else:
        panel.inputs = [Path('C:/another.docx')]
    assert not panel.start() and not DeferredThread.pending
    assert panel.office_scope is None and '重新选择' in panel.status.get()


def test_office_scope_cannot_mix_external_scope_or_persist_across_restart(panel, root):
    office_selection(panel)
    panel.scope_controls.sites.set('https://example.com/')
    assert not panel.start() and not DeferredThread.pending
    assert '不能与网页或窗口范围混用' in panel.status.get()
    assert 'office' not in panel._state_payload()
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    assert restored.office_scope is None and not panel.store.calls
    restored.close()


def test_new_handoff_source_and_completed_carry_clear_office_permission(panel):
    office_selection(panel)
    assert panel.offer_handoff('修改指定办公位置') == 'adopted'
    assert panel.office_scope is None
    office_selection(panel)
    panel.clear_source()
    assert panel.office_scope is None
    office_selection(panel)
    panel.record = {'id': 'ready', 'status': 'execution_completed', 'run_root': 'C:/source/run',
                    'artifacts': [{'path': 'C:/source/edited.docx', 'sha256': 'a' * 64}]}
    assert panel.carry() and panel.office_scope is None


def test_office_catalog_uses_existing_inputs_and_selector_without_model(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui, office_scope_panel
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx'), Path('C:/notes.txt')]
    seen, selected = [], []
    catalog = {'files': [], 'artifact_refs': None}
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda base, files, **kwargs:
                        seen.append((files, kwargs)) or catalog)
    monkeypatch.setattr(office_ui.filedialog, 'askopenfilenames', lambda **kwargs:
                        pytest.fail('existing Office input must not reopen finder'))
    def selector(parent, actual, callback):
        assert actual is catalog
        selected.append(callback)
        return tk.Toplevel(parent)
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', selector)
    assert panel.office_controls.choose()
    finish(panel)
    assert panel.running and not panel.store.calls and selected
    assert seen[0][0] == [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'approve_selection', lambda task, actual, chosen:
                        {'task': task, 'scope': chosen})
    win = panel.office_controls.dialog
    selected[0]({'scope': 'chosen'})
    win.destroy()
    finish(panel)
    assert not panel.running and not panel.store.calls
    assert panel.office_scope == {'task': '编辑正文', 'scope': {'scope': 'chosen'}}


def test_cloud_range_proposal_uses_flat_confirmation_and_reopens_without_model(panel, monkeypatch):
    import sys
    from types import ModuleType
    from copy import deepcopy
    from agent_service import dsh_native_office_panel as office_ui, office_scope_panel
    backend = ModuleType('agent_service.dsh_native_office_proposal')
    backend.reserve_proposal = lambda base: 'C:/reserved-proposal'
    monkeypatch.setitem(sys.modules, backend.__name__, backend)
    panel.draft.adopt('只修改预算B2')
    panel.inputs = [Path('C:/existing.xlsx')]
    catalog = {'files': [{'path': 'C:/existing.xlsx', 'sha256': 'a' * 64,
        'kind': 'spreadsheet', 'entries': [
            {'at': {'sheet': '预算', 'cell': 'B2'}, 'value': 28, 'editable': True}]}],
        'artifact_refs': None}
    bundle = {'record': 'C:/proposal', 'instruction': '只修改预算B2',
              'original_instruction': '只修改预算B2', 'answers': [],
              'kind': 'selection', 'indices': [[0, 0]], 'catalog': catalog}
    calls, approved = [], []
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *a, **kw: calls.append('catalog') or catalog)
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', lambda *a:
                        pytest.fail('cloud suggestions use their concentrated confirmation'))
    backend.propose = lambda *a, **kw: calls.append('model') or deepcopy(bundle)
    backend.load_proposal = lambda record: calls.append('load') or deepcopy(bundle)
    monkeypatch.setattr(office_ui, 'approve_selection', lambda task, cat, chosen:
                        approved.append(chosen) or {'task': task})
    assert panel.office_controls.choose(proposal=True)
    finish(panel)
    assert calls == ['catalog'] and panel.running
    finish(panel)
    assert calls == ['catalog', 'model'] and not panel.running
    dialog = panel.office_controls.dialog
    assert dialog is not None and not panel.office_scope
    texts = [w.get('1.0', 'end-1c') for w in dialog.winfo_children() if isinstance(w, tk.Text)]
    assert any('C:/existing.xlsx' in text and 'B2' in text and '28' in text for text in texts)
    # Exercise the actual user close path, not the internal dialog helper.
    panel.office_scope = {'old': 'authorization'}
    dialog.tk.call(dialog.protocol('WM_DELETE_WINDOW'))
    assert panel.office_scope is None and panel.office_controls.proposals.bundle is not None
    assert panel.office_controls.choose(proposal=True)
    finish(panel)
    assert calls == ['catalog', 'model', 'load']
    assert panel.office_controls.proposals.confirm()
    assert not approved
    finish(panel)
    assert calls == ['catalog', 'model', 'load', 'load']
    assert len(approved) == 1 and panel.office_scope == {'task': '只修改预算B2'}
    assert not panel.store.calls


def test_verified_non_office_source_offers_files_without_replacing_original_source(panel, monkeypatch):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui, office_scope_panel
    panel.draft.adopt('将报告用于修改办公文件')
    source = panel.source_run = Path('C:/verified-text/run')
    panel.inputs = [Path('C:/notes.txt')]
    inspected, catalogs, selected = [], [], []
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root:
                        inspected.append(root) or {'artifacts': [
                            {'path': 'C:/verified-text/report.txt', 'sha256': 'a' * 64}]})
    monkeypatch.setattr(office_ui.office_handoff, 'select_outputs', lambda *args, **kwargs:
                        pytest.fail('verified non-Office source must not call select_outputs([])'))
    monkeypatch.setattr(office_ui.filedialog, 'askopenfilenames', lambda **kwargs: ['C:/new.docx'])
    catalog = {'files': [], 'artifact_refs': None}
    monkeypatch.setattr(office_ui.office_scope, 'inspect_files', lambda session, files, **kwargs:
                        catalogs.append((files, kwargs['artifact_refs'])) or catalog)
    def selector(parent, actual, callback):
        assert actual is catalog
        selected.append(callback)
        return tk.Toplevel(parent)
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', selector)
    monkeypatch.setattr(office_ui, 'approve_selection', lambda *args: {'approved': 'new-office'})
    assert panel.office_controls.choose()
    finish(panel)
    assert inspected == [source] and len(DeferredThread.pending) == 1
    assert panel.source_run == source and panel.inputs == [Path('C:/notes.txt')]
    finish(panel)
    win = panel.office_controls.dialog
    selected[0]({'scope': 'new-office'})
    win.destroy()
    finish(panel)
    assert catalogs == [(['C:/new.docx'], None)]
    assert panel.office_scope == {'approved': 'new-office'} and panel.office_controls.current()
    assert panel.source_run == source and panel.inputs == [Path('C:/notes.txt')]
    assert not panel.store.calls


@pytest.mark.parametrize('result', ['cancel', 'draft_changed'])
def test_non_office_fallback_cancel_or_draft_change_preserves_source_and_releases_busy(panel, monkeypatch, result):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui
    panel.draft.adopt('编辑办公文件')
    source = panel.source_run = Path('C:/verified-text/run')
    changes = []
    panel.on_busy = changes.append
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root: {'artifacts': []})
    def choose(**kwargs):
        if result == 'draft_changed':
            panel.draft.adopt('新草稿')
            return ['C:/new.docx']
        return []
    monkeypatch.setattr(office_ui.filedialog, 'askopenfilenames', choose)
    assert panel.office_controls.choose()
    finish(panel)
    assert not panel.running and changes == [True, False] and not DeferredThread.pending
    assert panel.source_run == source and panel.office_scope is None and not panel.store.calls
    assert panel.draft.snapshot()['text'] == ('新草稿' if result == 'draft_changed' else '编辑办公文件')


def test_bad_managed_source_never_opens_non_office_fallback_finder(panel, monkeypatch):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui
    panel.draft.adopt('编辑办公文件')
    panel.source_run = Path('C:/bad-managed/run')
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root:
                        {'artifacts': [{'path': 'C:/managed.docx', 'sha256': 'a' * 64}]})
    def reject(records):
        raise ValueError('original_receipt_missing')
    monkeypatch.setattr(office_ui.office_handoff, 'select_outputs', reject)
    monkeypatch.setattr(office_ui.filedialog, 'askopenfilenames', lambda **kwargs:
                        pytest.fail('bad managed source must never fall back to external file finder'))
    assert panel.office_controls.choose()
    finish(panel)
    assert not panel.running and 'original_receipt_missing' in panel.status.get()
    assert panel.source_run == Path('C:/bad-managed/run') and not DeferredThread.pending


def test_closed_office_selector_restores_controls_without_dispatch(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *args, **kwargs:
                        {'files': [], 'artifact_refs': None})
    assert panel.office_controls.choose()
    finish(panel)
    assert panel.running
    panel.office_controls.dialog.destroy()
    assert not panel.running and panel.office_scope is None
    assert not panel.store.calls and str(panel.start_button['state']) == 'normal'


def test_catalog_result_rejects_draft_changed_while_local_worker_pending(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *args, **kwargs: {})
    assert panel.office_controls.choose()
    panel.draft.adopt('新的指令')
    finish(panel)
    assert not panel.running and panel.office_scope is None
    assert panel.office_controls.dialog is None and not panel.store.calls


def test_stop_pending_catalog_releases_busy_when_worker_returns(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui
    changes = []
    panel.on_busy = changes.append
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *args, **kwargs: {})
    assert panel.office_controls.choose()
    panel.stop()
    assert panel.running and panel.stop_event.is_set()
    finish(panel)
    assert not panel.running and changes == [True, False]
    assert panel.office_controls.dialog is None and not panel.store.calls


def test_changed_draft_while_selector_open_releases_busy_without_double_destroy(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui, office_scope_panel
    selected = []
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *args, **kwargs: {})
    def selector(parent, catalog, callback):
        selected.append(callback)
        return tk.Toplevel(parent)
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', selector)
    panel.office_controls.choose()
    finish(panel)
    win = panel.office_controls.dialog
    panel.draft.adopt('下一任务')
    selected[0]({'scope': []})
    assert win.winfo_exists()  # Existing selector owns destruction after callback.
    win.destroy()
    assert not panel.running and panel.office_scope is None and not DeferredThread.pending


def test_office_selector_display_failure_is_local_and_releases_busy(panel, monkeypatch):
    from agent_service import dsh_native_office_panel as office_ui, office_scope_panel
    panel.draft.adopt('编辑正文')
    panel.inputs = [Path('C:/existing.docx')]
    monkeypatch.setattr(office_ui, 'catalog_sources', lambda *args, **kwargs: {})
    def fail(*args):
        raise RuntimeError('local sensitive details')
    monkeypatch.setattr(office_scope_panel, 'open_scope_selector', fail)
    panel.office_controls.choose()
    finish(panel)
    assert not panel.running and panel.office_scope is None and not panel.store.calls
    assert '无法显示' in panel.status.get() and 'sensitive' not in panel.status.get()


@pytest.mark.parametrize('approved', [True, False])
def test_office_review_shows_original_diff_and_returns_only_plan_hash(panel, monkeypatch, approved):
    from agent_service import computer_agent
    from agent_service.dsh_gui import Review
    import time
    monkeypatch.setattr(computer_agent, 'describe', lambda plan: '原值甲 → 新值乙；原始计划 ' + plan['sha256'])
    request = Review({'sha256': 'c' * 64, 'prepared_at': time.time()})
    panel.running = True
    panel.messages.put(('office_review', request, None))
    panel.window.after_cancel(panel.poll_id)
    panel.poll()
    assert panel.running and not request.done.is_set()
    win = panel.office_controls.dialog
    texts = [w for w in win.winfo_children() if isinstance(w, tk.Text)]
    assert '原值甲 → 新值乙' in texts[0].get('1.0', 'end')
    row = next(w for w in win.winfo_children() if isinstance(w, ui.ttk.Frame))
    target = '确认这些修改' if approved else '拒绝并停止'
    next(w for w in row.winfo_children() if isinstance(w, ui.ttk.Button) and w['text'] == target).invoke()
    assert request.answer == ('c' * 64 if approved else None)
    assert panel.stop_event.is_set() is (not approved)
    assert panel.office_controls.dialog is None and panel.running
    panel.running = False


def test_review_timeout_and_stop_close_dialog_and_refuse_approval(panel, monkeypatch):
    from agent_service import computer_agent
    from agent_service.dsh_gui import Review
    import time
    monkeypatch.setattr(computer_agent, 'describe', lambda plan: '甲→乙')
    request = Review({'sha256': 'c' * 64, 'prepared_at': time.time()})
    panel.office_controls.show_review(request)
    request.deadline = time.monotonic() - 1
    panel.office_controls.poll()
    assert request.done.is_set() and request.answer is None
    assert panel.stop_event.is_set() and panel.office_controls.dialog is None
    panel.stop_event.clear()
    request = Review({'sha256': 'd' * 64, 'prepared_at': time.time()})
    panel.office_controls.show_review(request)
    panel.running = True
    panel.stop()
    assert request.done.is_set() and request.answer is None
    assert panel.office_controls.dialog is None and panel.running
    panel.running = False


def test_office_review_display_failure_rejects_and_keeps_worker_owned(panel, monkeypatch):
    from agent_service import computer_agent
    from agent_service.dsh_gui import Review
    import time
    def fail(plan):
        raise RuntimeError('local sensitive details')
    monkeypatch.setattr(computer_agent, 'describe', fail)
    request = Review({'sha256': 'c' * 64, 'prepared_at': time.time()})
    panel.running = True
    panel.messages.put(('office_review', request, None))
    panel.window.after_cancel(panel.poll_id)
    panel.poll()
    assert request.done.is_set() and request.answer is None
    assert panel.stop_event.is_set() and panel.running
    assert panel.office_controls.dialog is None and 'sensitive' not in panel.status.get()
    panel.running = False


def test_completed_office_source_refs_are_preserved_before_catalog(panel, monkeypatch):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui
    records = [{'path': 'C:/verified/edited.docx', 'sha256': 'a' * 64}]
    refs = [{'artifact': records[0]['path'], 'sha256': 'a' * 64, 'original_receipt': 'intact'}]
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root:
                        {'office_sources': {'records': records, 'artifact_refs': refs}})
    seen = []
    catalog = {'files': records, 'artifact_refs': refs}
    monkeypatch.setattr(office_ui.office_scope, 'inspect_files', lambda session, files, **kwargs:
                        seen.append((files, kwargs)) or catalog)
    assert office_ui.catalog_sources(panel.store.base, [], source_run=Path('C:/source/run')) == catalog
    assert seen[0][0] == [records[0]['path']] and seen[0][1]['artifact_refs'] == refs


def test_office_handoff_mixed_reference_slots_stay_bound_to_original_records(panel, monkeypatch):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui
    records = [{'path': 'C:/original.docx', 'sha256': 'a' * 64},
               {'path': 'C:/managed.xlsx', 'sha256': 'b' * 64}]
    ref = {'artifact': 'C:/managed.xlsx', 'sha256': 'b' * 64, 'receipt': 'original'}
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root:
                        {'office_sources': {'records': records, 'artifact_refs': [None, ref]}})
    seen = []
    def inspect(session, files, **kwargs):
        seen.append((files, kwargs['artifact_refs']))
        return {'files': [dict(next(r for r in records if r['path'] == files[0]), entries=[])],
                'artifact_refs': kwargs['artifact_refs']}
    monkeypatch.setattr(office_ui.office_scope, 'inspect_files', inspect)
    catalog = office_ui.catalog_sources(panel.store.base, [], source_run=Path('C:/source/run'))
    assert catalog['artifact_refs'] == [None, ref]
    assert seen == [(['C:/original.docx'], None), (['C:/managed.xlsx'], [ref])]
    changed = dict(records[0], sha256='c' * 64, entries=[])
    monkeypatch.setattr(office_ui.office_scope, 'inspect_files', lambda *args, **kwargs: {'files': [changed]})
    with pytest.raises(ValueError, match='native_office_source_changed'):
        office_ui.catalog_sources(panel.store.base, [], source_run=Path('C:/source/run'))


def test_legacy_managed_provenance_failure_does_not_downgrade_to_external(panel, monkeypatch):
    from agent_service import dsh_native_tasks, dsh_native_office_panel as office_ui
    monkeypatch.setattr(dsh_native_tasks, '_inspect_run', lambda root:
                        {'artifacts': [{'path': 'C:/managed.docx', 'sha256': 'a' * 64}]})
    def reject(records):
        raise ValueError('original_receipt_missing')
    monkeypatch.setattr(office_ui.office_handoff, 'select_outputs', reject)
    monkeypatch.setattr(office_ui.office_scope, 'inspect_files', lambda *args, **kwargs:
                        pytest.fail('managed provenance cannot fall back to raw catalog'))
    with pytest.raises(ValueError, match='original_receipt_missing'):
        office_ui.catalog_sources(panel.store.base, [], source_run=Path('C:/source/run'))
    with pytest.raises(ValueError, match='partial_source_unsupported'):
        office_ui.catalog_sources(panel.store.base, [], source_run=Path('C:/source/run'), source_kind='verified_partial')


def test_scope_canonicalization_keeps_original_records_and_enforces_twenty(panel, monkeypatch):
    from agent_service import dsh_native_office, dsh_native_office_panel as office_ui, office_scope
    rows = [{'at': {'paragraph_index': i}, 'value': f'p{i}', 'editable': True} for i in range(21)]
    catalog = {'artifact_refs': None, 'files': [
        {'path': 'C:/original.docx', 'sha256': 'a' * 64, 'kind': 'document', 'entries': rows}]}
    seen = []
    monkeypatch.setattr(dsh_native_office, 'prepare_office', lambda task, records, scope, **kwargs:
                        seen.append((task, records, scope, kwargs)) or {'approved': True})
    chosen = office_scope.selection_from_indices(catalog, [(0, 0)])
    assert office_ui.approve_selection('编辑', catalog, chosen) == {'approved': True}
    assert seen == [('编辑', [{'path': 'C:/original.docx', 'sha256': 'a' * 64}],
                     [{'source_id': 'e1', 'locations': [{'at': {'paragraph_index': 0}}]}], {'artifact_refs': None})]
    too_many = office_scope.selection_from_indices(catalog, [(0, i) for i in range(21)])
    with pytest.raises(ValueError, match='over_20'):
        office_ui.approve_selection('编辑', catalog, too_many)
    assert len(seen) == 1


def _save_office_suggestion(panel, monkeypatch, *, kind='clarify'):
    from agent_service.dsh_native_office_proposal_panel import OfficeProposalControls
    monkeypatch.setattr(OfficeProposalControls, '_dialog', lambda self: None)
    panel.draft.adopt('原办公任务')
    panel.handoff = {'ticket': panel.draft.snapshot(),
        'source': (panel.source_run, tuple(panel.inputs), panel.source_kind),
        'context': {'main_revision': 7, 'original': '原主界面任务'}}
    controls = panel.office_controls
    controls.ticket, controls.anchor = panel.draft.snapshot(), controls.binding()
    controls.proposals.capture()
    bundle = {'record': str(panel.store.base / 'saved-proposal'), 'instruction': '原办公任务',
              'kind': kind, 'catalog': {'files': [], 'artifact_refs': None}}
    controls.proposals.show({'generation': controls.proposals.generation, 'bundle': bundle})
    return bundle


@pytest.mark.parametrize('kind', ['clarify', 'selection'])
def test_unconfirmed_office_restart_only_recovers_original_record(panel, root, monkeypatch, kind):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch, kind=kind)
    panel.office_scope = {'old': 'must not survive'}
    seen = []
    monkeypatch.setattr(backend, 'recover_proposal', lambda record: seen.append(record) or dict(bundle), raising=False)
    monkeypatch.setattr(backend, 'propose', lambda *a, **kw: pytest.fail('paid replay'))
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    assert restored.running and restored.restore_inspection
    assert restored.office_scope is None and restored.scope_controls.selection() == {'sites': '', 'windows': []}
    finish(restored)
    assert seen == [bundle['record']] and not restored.store.calls
    assert restored.office_controls.proposals.bundle == bundle
    assert restored.handoff['context'] == {'main_revision': 7, 'original': '原主界面任务'}
    assert restored.handoff['ticket'] == restored.draft.snapshot()
    assert not restored.running and not DeferredThread.pending
    restored.close()


def test_office_restart_failure_preserves_pointer_and_never_new_proposal(panel, root, monkeypatch):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch)
    seen = []
    def fail(record):
        seen.append(record)
        raise ValueError('native_office_proposal_attempt_incomplete_no_retry')
    monkeypatch.setattr(backend, 'recover_proposal', fail, raising=False)
    monkeypatch.setattr(backend, 'propose', lambda *a, **kw: pytest.fail('paid replay'))
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    finish(restored)
    assert restored._state_payload()['office_proposal']['record'] == bundle['record']
    assert restored.office_scope is None and restored.office_controls.proposals.restore_failed
    assert restored.office_controls.choose(proposal=True)
    finish(restored)
    assert seen == [bundle['record']] * 2 and not restored.store.calls
    restored.close()


def test_restart_recheck_preserves_newer_native_draft_and_queues_main_handoff(panel, root, monkeypatch):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch)
    monkeypatch.setattr(backend, 'recover_proposal', lambda record: dict(bundle), raising=False)
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    restored.draft.adopt('用户在核验期间写的新草稿')
    assert restored.offer_handoff('另一条主界面任务', context={'new': True}) == 'queued'
    finish(restored)
    assert restored.draft.snapshot()['text'] == '用户在核验期间写的新草稿'
    assert restored.pending_handoff['text'] == '另一条主界面任务'
    assert restored.office_scope is None and not restored.office_controls.proposals.requested
    assert not restored.store.calls
    restored.retain_handoff()
    restored.close()


def test_office_restart_drops_stale_main_authority_and_keeps_native_task(panel, root, monkeypatch):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch)
    monkeypatch.setattr(backend, 'recover_proposal', lambda record: dict(bundle), raising=False)
    panel.close()
    restored = ui.NativeDSHPanel(root, store=panel.store, handoff_is_current=lambda context: False)
    restored.window.withdraw()
    finish(restored)
    assert restored.handoff is None and restored.draft.snapshot()['text'] == '原办公任务'
    assert restored.office_controls.proposals.bundle == bundle
    assert restored.office_controls.proposals.current() and not restored.store.calls
    restored.close()


def test_same_main_handoff_reuses_suggestion_and_new_context_requires_choice(panel, monkeypatch):
    bundle = _save_office_suggestion(panel, monkeypatch)
    context = dict(panel.handoff['context'])
    assert panel.offer_handoff('原办公任务', context=context) == 'adopted'
    assert panel.office_controls.proposals.bundle == bundle and not DeferredThread.pending
    assert panel.offer_handoff('原办公任务', context={'main_revision': 8}) == 'conflict'
    assert panel.draft.snapshot()['text'] == '原办公任务'
    assert panel.retain_handoff()
    assert panel.handoff is None and panel.office_controls.proposals.current()
    assert panel.office_controls.proposals.state()['record'] == bundle['record']
    assert panel.office_controls.proposals.state()['handoff_context'] is None


def test_dispatched_restart_inspects_original_task_preserving_new_native_draft(panel, root, monkeypatch):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch)
    record = panel.store.prepare('原办公任务')
    state = panel._state_payload()
    state['draft'] = '用户在运行期间写的新草稿'
    panel.close()
    panel.state_path.write_bytes(panel._encode_state(state))
    monkeypatch.setattr(backend, 'recover_proposal', lambda record: {
        'recovery': 'dispatched', 'task_id': '1', 'record': bundle['record']}, raising=False)
    before = list(panel.store.calls)
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    finish(restored)
    assert panel.store.calls == before + [('inspect', '1')]
    assert restored.current_id == '1' and restored.record == record
    assert restored.draft.snapshot()['text'] == '用户在运行期间写的新草稿'
    assert restored.office_scope is None and restored.handoff is None
    assert 'office_proposal' not in restored._state_payload()
    restored.close()


def test_proposal_pointer_survives_worker_until_prepared_task_is_saved(panel, monkeypatch):
    import json
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch, kind='selection')
    panel.office_scope = {'approved': True}
    original_prepare, original_execute = panel.store.prepare, panel.store.execute
    events = []
    monkeypatch.setattr(panel.store, 'prepare', lambda task, **kw: original_prepare(task))
    monkeypatch.setattr(backend, 'mark_proposal_dispatched',
        lambda record, task: events.append(('marker', record, task['id'])), raising=False)
    def execute(task_id, **kw):
        saved = json.loads(panel.state_path.read_bytes())
        assert saved['office_proposal']['record'] == bundle['record'] and saved['current_id'] is None
        assert events == [('marker', bundle['record'], task_id)]
        events.append(('execute', task_id))
        return original_execute(task_id)
    monkeypatch.setattr(panel.store, 'execute', execute)
    assert panel.start()
    assert panel.office_proposal_inflight['record'] == bundle['record']
    assert panel.office_controls.proposals.bundle is None
    finish(panel)
    assert events == [('marker', bundle['record'], '1'), ('execute', '1')]
    saved = json.loads(panel.state_path.read_bytes())
    assert saved['current_id'] == '1' and 'office_proposal' not in saved


def test_dispatch_marker_failure_never_executes_or_allows_automatic_new_attempt(panel, monkeypatch):
    from agent_service import dsh_native_office_proposal as backend
    bundle = _save_office_suggestion(panel, monkeypatch, kind='selection')
    panel.office_scope = {'approved': True}
    original_prepare = panel.store.prepare
    monkeypatch.setattr(panel.store, 'prepare', lambda task, **kw: original_prepare(task))
    def fail(record, task):
        raise ValueError('native_office_proposal_dispatch_marker_failed')
    monkeypatch.setattr(backend, 'mark_proposal_dispatched', fail, raising=False)
    monkeypatch.setattr(panel.store, 'execute', lambda *a, **kw: pytest.fail('execute before durable marker'))
    assert panel.start()
    finish(panel)
    assert panel.office_scope is None and panel.office_controls.proposals.restore_failed
    assert panel._state_payload()['office_proposal']['record'] == bundle['record']
    assert not panel.start() and not DeferredThread.pending


@pytest.mark.parametrize('action', ['close', 'stop'])
@pytest.mark.parametrize('stage', ['initial', 'answer', 'confirmation'])
def test_queued_office_success_then_stop_or_close_preserves_readonly_restart(
        panel, root, monkeypatch, action, stage):
    import json
    from agent_service import dsh_native_office_proposal as backend, dsh_native_office_panel as office_ui
    original = _save_office_suggestion(panel, monkeypatch, kind='selection')
    c = panel.office_controls.proposals
    recovered = dict(original)
    model_calls, recovered_records = [], []
    if stage == 'initial':
        c.bundle = None
        monkeypatch.setattr(backend, 'reserve_proposal', lambda base: original['record'])
        monkeypatch.setattr(backend, 'propose', lambda *a, **kw: model_calls.append('initial') or recovered)
        assert c.start(original['catalog'])
    elif stage == 'answer':
        recovered.update(record=original['record'] + '-child', instruction='原办公任务；补充确认预算')
        monkeypatch.setattr(backend, 'continue_proposal',
            lambda *a, **kw: model_calls.append('answer') or recovered)
        assert c.answer('确认预算')
    else:
        monkeypatch.setattr(backend, 'load_proposal', lambda record: dict(original))
        monkeypatch.setattr(office_ui, 'approve_selection', lambda *a, **kw: {'approved': True})
        monkeypatch.setattr(office_ui.office_scope, 'selection_from_indices', lambda *a: {})
        original['indices'] = []
        c.bundle = dict(original)
        assert c.confirm()
    # Finish the worker but leave its successful result queued for Tk's poll.
    DeferredThread.pending.pop(0)()
    assert panel.running and not panel.messages.empty()
    getattr(panel, action)()
    panel.window.after_cancel(panel.poll_id)
    panel.poll()
    assert panel.office_scope is None
    if action == 'stop':
        assert c.restore_failed and c.restart_record == original['record']
        panel.close()
    assert panel.closed
    saved = json.loads(panel.state_path.read_bytes())
    assert saved['office_proposal']['record'] == original['record']
    assert saved['draft'] == '原办公任务'
    monkeypatch.setattr(backend, 'propose', lambda *a, **kw: pytest.fail('repeat initial model call'))
    monkeypatch.setattr(backend, 'continue_proposal', lambda *a, **kw: pytest.fail('repeat answer model call'))
    monkeypatch.setattr(backend, 'recover_proposal',
        lambda record: recovered_records.append(record) or recovered)
    restored = ui.NativeDSHPanel(root, store=panel.store)
    restored.window.withdraw()
    finish(restored)
    assert recovered_records == [original['record']]
    assert restored.office_controls.proposals.bundle == recovered and restored.office_scope is None
    assert restored.draft.snapshot()['text'] == recovered['instruction']
    assert model_calls == ([] if stage == 'confirmation' else [stage])
    assert not restored.store.calls
    restored.close()


@pytest.mark.parametrize('deferred', ['callback', 'pending'])
@pytest.mark.parametrize('stage', ['answer', 'confirmation'])
def test_main_draft_or_pending_handoff_preserves_paid_native_result_for_readonly_recovery(
        panel, root, monkeypatch, deferred, stage):
    from agent_service import dsh_native_office_proposal as backend, dsh_native_office_panel as office_ui
    original = _save_office_suggestion(panel, monkeypatch, kind='selection')
    c = panel.office_controls.proposals
    recovered = dict(original)
    if stage == 'answer':
        recovered.update(record=original['record'] + '-child', instruction='原办公任务；补充确认预算')
        monkeypatch.setattr(backend, 'continue_proposal', lambda *a, **kw: recovered)
        assert c.answer('确认预算')
    else:
        original['indices'] = []
        c.bundle = dict(original)
        monkeypatch.setattr(backend, 'load_proposal', lambda record: dict(original))
        monkeypatch.setattr(office_ui, 'approve_selection', lambda *a, **kw: {'approved': True})
        monkeypatch.setattr(office_ui.office_scope, 'selection_from_indices', lambda *a: {})
        assert c.confirm()
    DeferredThread.pending.pop(0)()
    if deferred == 'callback':
        panel.handoff_is_current = lambda context: False
    else:
        panel.pending_handoff = {'text': '主界面另一条新草稿', 'inputs': None, 'context': {'new': True}}
    panel.window.after_cancel(panel.poll_id)
    panel.poll()
    assert c.restore_failed and c.state()['record'] == original['record']
    assert panel.draft.snapshot()['text'] == '原办公任务' and panel.office_scope is None
    calls = []
    monkeypatch.setattr(backend, 'propose', lambda *a, **kw: pytest.fail('repeat initial model call'))
    monkeypatch.setattr(backend, 'continue_proposal', lambda *a, **kw: pytest.fail('repeat answer model call'))
    monkeypatch.setattr(backend, 'recover_proposal', lambda record: calls.append(record) or recovered)
    if deferred == 'pending':
        assert panel.pending_handoff['text'] == '主界面另一条新草稿'
        assert panel.retain_handoff() and panel.handoff is None
        assert panel.office_controls.choose(proposal=True)
        finish(panel)
        assert c.bundle == recovered and panel.draft.snapshot()['text'] == recovered['instruction']
        assert not panel.store.calls and calls == [original['record']]
    else:
        panel.close()
        restored = ui.NativeDSHPanel(root, store=panel.store, handoff_is_current=lambda context: False)
        restored.window.withdraw()
        finish(restored)
        assert restored.handoff is None and restored.office_controls.proposals.bundle == recovered
        assert restored.draft.snapshot()['text'] == recovered['instruction']
        assert not restored.store.calls and calls == [original['record']]
        restored.close()


@pytest.mark.parametrize('main_changed', [False, True])
def test_zero_dispatch_prepare_failure_keeps_exact_main_draft_link_for_retry(panel, monkeypatch, main_changed):
    from agent_service.instruction_draft import InstructionDraft
    main = InstructionDraft(tk.Text(panel.window))
    context = main.adopt('核对包裹重量')
    original = panel.store.prepare
    attempts, completed = [], []
    def prepare(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise ValueError('calculator_window_unbound')
        return original(*args, **kwargs)
    monkeypatch.setattr(panel.store, 'prepare', prepare)
    def done(ticket, record, ctx):
        completed.append(ctx)
        if ctx is not None:
            main.complete(ctx)
    panel.on_completed = done
    assert panel.offer_handoff('核对包裹重量', context=context) == 'adopted'
    assert panel.start()
    finish(panel)
    assert not panel.store.tasks and panel.handoff is not None
    assert not completed and main.snapshot()['text'] == '核对包裹重量'
    if main_changed:
        main.adopt('新的未执行草稿')
    assert panel.start()
    finish(panel)
    assert completed == [context] and panel.handoff is None
    assert main.snapshot()['text'] == ('新的未执行草稿' if main_changed else '')
    main.close()
