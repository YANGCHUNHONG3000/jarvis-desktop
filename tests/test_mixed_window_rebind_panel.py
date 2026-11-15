"""Replacement selection cannot spend, execute or bypass explicit review."""
from copy import deepcopy

import pytest

from agent_service import mixed_tasks_panel as module
from test_mixed_tasks_panel import panel, view, finish, run_worker


def eligible(panel):
    panel.task_root = 'original-root'
    panel.view = view(panel.task_root, kind='windows')
    panel.view['can_rebind'] = True
    return panel.view


def no_paid_or_execution(monkeypatch):
    from agent_service import model
    monkeypatch.setattr(model, 'CloudClient', lambda **kw: pytest.fail('local identity review only'))
    monkeypatch.setattr(module.core, 'execute', lambda *a, **kw: pytest.fail('no execution approval'))


def test_selected_replacement_is_copied_and_reviewed_without_api_or_execution(panel, monkeypatch):
    eligible(panel)
    no_paid_or_execution(monkeypatch)
    chosen = {'hwnd': 22, 'title': 'new'}
    calls = []
    def propose(root, slot, window, **kwargs):
        calls.append((root, slot, window))
        return view(root, 'window_rebind_review', kind='windows')
    monkeypatch.setattr(module.core, 'propose_window_rebind', propose, raising=False)
    assert panel.rebind('w1', chosen)
    chosen['hwnd'] = 999
    assert not calls
    finish(panel)
    assert calls == [('original-root', 'w1', {'hwnd': 22, 'title': 'new'})]
    assert panel.view['state'] == 'window_rebind_review'
    assert module.actions(panel.view)['bind'] and not module.actions(panel.view)['execute']


def test_approval_binds_exact_proposal_and_does_not_execute(panel, monkeypatch):
    eligible(panel)
    no_paid_or_execution(monkeypatch)
    panel.view.update(state='window_rebind_review', window_rebind={'proposal_sha256': 'a'*64})
    calls = []
    def approve(root, sha, **kwargs):
        calls.append((root, sha))
        return view(root, 'preview', kind='windows')
    monkeypatch.setattr(module.core, 'approve_window_rebind', approve, raising=False)
    assert panel.approve_rebind()
    panel.view['window_rebind']['proposal_sha256'] = 'b'*64
    finish(panel)
    assert calls == [('original-root', 'a'*64)]
    assert module.actions(panel.view)['execute']


@pytest.mark.parametrize('state', ['unknown', 'planning_pending', 'complete'])
def test_no_identity_recovery_without_core_eligibility(panel, state):
    panel.view = view('original-root', state, kind='windows')
    assert not panel.rebind('w1', {'hwnd': 22})
    assert not panel.approve_rebind()


def test_inventory_stays_local_and_ui_selection_runs_only_after_worker(panel, monkeypatch):
    from agent_service import windows_access
    original = deepcopy(eligible(panel))
    no_paid_or_execution(monkeypatch)
    candidates = [{'hwnd': 22, 'title': 'new'}]
    monkeypatch.setattr(module.core, 'inspect', lambda root: deepcopy(original))
    class Backend:
        def list_windows(self, **kwargs):
            assert panel._test['worker'][0]
            return deepcopy(candidates)
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', Backend)
    shown = []
    def choose(snapshot, values):
        assert not panel._test['worker'][0]
        shown.append((snapshot, values))
    monkeypatch.setattr(panel, '_choose_replacement', choose)
    assert panel.rebind()
    run_worker(panel)
    assert not shown
    panel.poll()
    assert shown == [(original, candidates)]


def test_cancelled_inventory_never_opens_confirmation(panel, monkeypatch):
    from agent_service import windows_access
    original = deepcopy(eligible(panel))
    monkeypatch.setattr(module.core, 'inspect', lambda root: original)
    class Backend:
        def list_windows(self, **kwargs):
            return []
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', Backend)
    monkeypatch.setattr(panel, '_choose_replacement', lambda *args: pytest.fail('cancelled'))
    assert panel.rebind()
    run_worker(panel)
    panel.stop()
    panel.poll()
    assert panel.view == original


def test_refresh_after_failure_uses_original_root_readonly(panel, monkeypatch):
    panel.task_root, panel.view = 'original-root', None
    no_paid_or_execution(monkeypatch)
    calls = []
    monkeypatch.setattr(module.core, 'inspect', lambda root: calls.append(root) or view(root))
    assert panel.refresh()
    finish(panel)
    assert calls == ['original-root']


def test_review_does_not_claim_same_document_from_title():
    window = {'title': 'same title', 'hwnd': 22, 'pid': 44, 'image': 'wps.exe'}
    lines = '\n'.join(module.replacement_lines({'old_window': window, 'new_window': window,
        'completed_ids': ['c1'], 'remaining_ids': ['c2'],
        'remaining_goal': {'conditions': [{'window': window, 'selector': {'name': 'Downloads'},
                                         'state': 'expanded', 'value': True, 'retain': False}]},
        'observation': {'controls': [{'name': '查找'}, {'name': '查找'}]}}))
    assert '不代表已证明它是同一目录或同一文档' in lines
    assert '已完成目标（不会重做）：c1' in lines and '剩余目标：c2' in lines
    assert 'Downloads：expanded' in lines


def test_wps_review_shows_full_paths_and_native_document_fingerprints():
    window = {'title': 'edited-document.docx', 'hwnd': 22, 'pid': 44, 'image': 'wps.exe'}
    doc = {'path': 'C:/tasks/new/edit/edited-document.docx', 'format': 'docx', 'sha256': 'a'*64}
    lines = '\n'.join(module.replacement_lines({'old_window': window, 'new_window': window,
        'documents': {'old': doc, 'new': deepcopy(doc)},
        'completed_ids': ['c1'], 'remaining_ids': ['c2']}))
    assert lines.count(doc['path']) == 2 and lines.count(doc['sha256']) == 2
    assert '已原生核对同一文件及字节' in lines and '切换到其他文档会停止' in lines
    assert '不代表已证明' not in lines
    assert '已完成目标（不会重做）：c1' in lines and '剩余目标：c2' in lines


def test_initial_windows_preview_includes_bound_document_before_approval():
    doc = {'path': 'C:/tasks/original/edited-spreadsheet.xlsx', 'format': 'xlsx', 'sha256': 'b'*64}
    current = {'kind': 'windows', 'plan': {'conditions': []},
               'windows_documents': [{'window': {}, 'document': doc}]}
    lines = '\n'.join(module.preview_lines(current))
    assert doc['path'] in lines and doc['sha256'] in lines and 'XLSX' in lines


def test_wrong_document_error_preserves_original_task_and_explains_reselection(panel, monkeypatch):
    eligible(panel)
    no_paid_or_execution(monkeypatch)
    def reject(*args, **kwargs):
        raise module.ComputerError('mixed_wps_document_changed')
    monkeypatch.setattr(module.core, 'propose_window_rebind', reject)
    assert panel.rebind('w1', {'hwnd': 22})
    finish(panel)
    assert panel.task_root == 'original-root' and panel.view is None
    assert '文件路径或字节不一致' in panel.label.values[-1]
    assert '不要凭同名标题确认' in panel.label.values[-1]
