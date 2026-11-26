from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

from agent_service.dsh_csv_edit_summary import history_summary


def test_compare_only_the_inspected_workspace_copies(tmp_path):
    workspace = tmp_path / 'workspace'
    def file(directory, data):
        directory.mkdir()
        path = directory / '数据.csv'
        path.write_bytes(data)
        return {'path': str(path), 'size': len(data), 'sha256': sha256(data).hexdigest()}
    workspace.mkdir()
    before = file(workspace / 'inputs', '编号,值\n007,1\n'.encode())
    after = file(workspace / 'outputs', '编号,值\n007,2\n'.encode())
    store = SimpleNamespace(_folder=lambda ident: tmp_path)
    record = {'id':'a', 'status':'execution_completed', 'inputs':[{'copy':before, 'source':{'path':'unused'}}],
              'artifacts':[after]}
    assert '1 处' in history_summary(store, record) and '第1行第2列（值）' in history_summary(store, record)
    assert history_summary(store, dict(record, status='failed')) is None
    assert history_summary(store, dict(record, artifacts=[after, after])) is None
    alien = file(tmp_path / 'elsewhere', '编号,值\n007,2\n'.encode())
    assert '与已核验回执不符' in history_summary(store, dict(record, artifacts=[alien]))
    assert '与已核验回执不符' in history_summary(store, dict(record, artifacts=[dict(after, sha256='0'*64)]))

    # Exercise the history selection and display without creating a Tk window.
    from agent_service.dsh_native_panel import NativeDSHPanel

    store.inspect = Mock(return_value=record)
    panel = Mock(current_id=record['id'], store=store)
    panel._work.side_effect = lambda kind, operation: NativeDSHPanel._show(panel, *operation())
    NativeDSHPanel.inspect_current(panel)
    store.inspect.assert_called_once_with(record['id'])
    shown = panel.detail.replace.call_args.args[-1]
    assert '第1行第2列（值）' in shown
    assert 'csv_edit_summary' not in record
