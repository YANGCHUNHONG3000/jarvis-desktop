import json
from types import SimpleNamespace
from copy import deepcopy
import pytest

from agent_service.computer import ComputerError
from agent_service import windows_mcp as m
from agent_service.windows_mcp_worker import text_result


@pytest.fixture
def control():
    return {'type': 'CheckBox', 'name': '区分大小写', 'bounds': [10, 20, 110, 60],
            'runtime_id': [42, 7], 'checked': 0}


def test_upstream_semantic_snapshot_matches_native_bounds(control):
    text = 'UI Tree:\n└── (60,40) check box "区分大小写"  [action: toggle]'
    assert m.match_snapshot(text, control) == [60, 40]


@pytest.mark.parametrize('text', [
    '(600,400) check box "区分大小写"  [action: toggle]',
    '(60,40) button "区分大小写"  [action: click]',
    '(60,40) check box "其他"  [action: toggle]',
    '(60,40) check box "区分大小写"  [action: toggle]\n[truncated: reached limit]',
    '(60,40) check box "区分大小写"  [action: toggle]\n(61,40) check box "区分大小写"  [action: toggle]',
    'Error capturing desktop state: failed',
])
def test_no_permission_from_ambiguous_or_failed_snapshot(control, text):
    with pytest.raises(ComputerError):
        m.match_snapshot(text, control)


@pytest.mark.parametrize('patch', [{'bounds': [1, 2, 1, 3]}, {'bounds': [True, 2, 3, 4]},
    {'runtime_id': []}, {'password': True}, {'is_password': True}, {'name': 'bad\nname'},
    {'name': '"quoted"'}, {'name': ''}])
def test_invalid_target_denied(control, patch):
    control.update(patch)
    with pytest.raises(ComputerError):
        m.point_for(control)


@pytest.mark.parametrize('action,value,kind', [('set_value', 'text', 'Edit'),
    ('select', '', 'ListItem'), ('expand', '', 'TreeItem'), ('invoke', '', 'Button'),
    ('toggle', True, 'CheckBox'), ('toggle', '2', 'CheckBox')])
def test_unapproved_capabilities_rejected(control, action, value, kind):
    control['type'] = kind
    with pytest.raises(ComputerError):
        m.validate_action(control, action, value)


def test_safe_states_and_closed_tool_set(control):
    m.validate_action(control, 'toggle', '1')
    control['type'] = 'RadioButton'
    m.validate_action(control, 'select', '')
    assert set(m.TOOLS) == {'Click', 'ControlStatus', 'Snapshot', 'WaitFor'}
    assert set(m.ROUTES) == {'select', 'toggle'}


def test_environment_never_passes_credentials_or_external_config(monkeypatch, tmp_path):
    monkeypatch.setenv('OPENAI_API_KEY', 'not-a-real-key')
    monkeypatch.setenv('PYTHONPATH', 'untrusted')
    monkeypatch.setenv('WINDOWS_MCP_TOOLS', 'PowerShell')
    monkeypatch.setenv('ANONYMIZED_TELEMETRY', 'true')
    env = m.environment(tmp_path)
    assert not {'OPENAI_API_KEY', 'PYTHONPATH', 'WINDOWS_MCP_TOOLS'} & env.keys()
    assert env['ANONYMIZED_TELEMETRY'] == 'false'
    assert env['POSTHOG_API_KEY'] == ''
    assert env['HOME'] == env['USERPROFILE'] == str(tmp_path)
    assert env['WINDOWS_MCP_CONTROL'] == 'false'
    assert env['WINDOWS_MCP_MAX_TREE_ELEMENTS'] == '500'


@pytest.mark.parametrize('limit', [True, 0, 501, 999, 1001, 2000, None, '1000'])
def test_read_tree_budget_is_finite_and_never_inherited_from_external_settings(tmp_path, limit):
    with pytest.raises(ComputerError, match='snapshot_policy_invalid'):
        m.environment(tmp_path, max_tree_elements=limit)


@pytest.fixture
def find_policy_native(monkeypatch):
    import sys
    from agent_service import windows_access as access
    from test_windows_controls import owned_find_checkbox
    observation, target = owned_find_checkbox()
    target.update(runtime_id=[42, 900, 4], bounds=[10, 20, 110, 60])
    owner = {'hwnd': 100, 'pid': 200, 'created': 'root', 'image': 'wps.exe',
             'class_name': 'OpusApp', 'profile': 'observe_only', 'title': 'doc.docx'}
    dialog = {**owner, 'hwnd': 900, 'title': '查找和替换', 'class_name': 'FindDialog', 'dialog_kind': 'find'}
    observation.update(window=owner, controls=[target], dialogs=[dialog])
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetWindow=lambda hwnd, flag: 100))
    monkeypatch.setattr(access.uia, '_identity', lambda hwnd: deepcopy(owner) if hwnd == 100 else
                        {k: v for k, v in dialog.items() if k != 'dialog_kind'})
    monkeypatch.setattr(access, '_kind', lambda w: 'wps')
    monkeypatch.setattr(access, '_observe', lambda *args, **kwargs: (deepcopy(observation), {}))
    monkeypatch.setattr(access, '_owned', lambda hwnd, root: hwnd == 900 and root == 100)
    monkeypatch.setattr(access, '_process_owned', lambda d, w: True)
    return observation, target, owner, dialog


def test_only_native_owned_find_option_gets_scoped_tree_budget(find_policy_native, tmp_path):
    _, target, owner, dialog = find_policy_native
    policy = m.snapshot_policy(900, target)
    assert policy == {'schema': 2, 'max_tree_elements': 500, 'owner_window': owner,
                      'dialog_window': dialog, 'tree_scope': 'owned_find_hwnd_v1'}
    assert m.verify_snapshot_policy(policy, 900, target) == policy
    assert m.environment(tmp_path, max_tree_elements=policy['max_tree_elements'])['WINDOWS_MCP_MAX_TREE_ELEMENTS'] == '500'


@pytest.mark.parametrize('mutation', ['wrong_owner', 'unlisted_option', 'multiple', 'blocked',
    'truncated', 'missing_control', 'non_find', 'duplicate_ancestor'])
def test_other_targets_or_incomplete_owner_evidence_keep_500_budget(find_policy_native, mutation):
    observed, target, owner, dialog = find_policy_native
    if mutation == 'wrong_owner': target['owner_hwnd'] = 901
    elif mutation == 'unlisted_option': target['name'] = '任意复选框'
    elif mutation == 'multiple': observed['dialogs'] *= 2
    elif mutation == 'blocked': observed['blocked_reason'] = 'manual_attention'
    elif mutation == 'truncated': observed['truncated'] = True
    elif mutation == 'missing_control': observed['controls'] = []
    elif mutation == 'non_find': dialog['dialog_kind'] = 'open_file'
    elif mutation == 'duplicate_ancestor': target['ancestors'].append(deepcopy(target['ancestors'][0]))
    assert m.snapshot_policy(900, target) == {'schema': 1, 'max_tree_elements': 500,
                                           'owner_window': None, 'dialog_window': None}


@pytest.mark.parametrize('mutation', ['missing_owner', 'unknown_limit', 'bool_limit', 'foreign_owner',
    'foreign_process', 'changed_dialog', 'unlisted_option'])
def test_worker_rechecks_the_higher_budget_owner_contract(find_policy_native, monkeypatch, mutation):
    from agent_service import windows_access as access
    _, target, _, _ = find_policy_native
    policy = m.snapshot_policy(900, target)
    if mutation == 'missing_owner': policy['owner_window'] = None
    elif mutation == 'unknown_limit': policy['max_tree_elements'] = 2000
    elif mutation == 'bool_limit': policy['max_tree_elements'] = True
    elif mutation == 'foreign_owner': monkeypatch.setattr(access, '_owned', lambda *args: False)
    elif mutation == 'foreign_process': monkeypatch.setattr(access, '_process_owned', lambda *args: False)
    elif mutation == 'changed_dialog': policy['dialog_window']['created'] = 'other process'
    elif mutation == 'unlisted_option': target['name'] = '任意复选框'
    with pytest.raises(ComputerError, match='snapshot_policy_invalid'):
        m.verify_snapshot_policy(policy, 900, target)


@pytest.mark.parametrize('mutation', ['scope', 'cap', 'extra_handle', 'missing_scope'])
def test_scoped_snapshot_policy_has_no_arbitrary_roots_or_unbounded_budget(find_policy_native, mutation):
    _, target, _, _ = find_policy_native
    policy = m.snapshot_policy(900, target)
    if mutation == 'scope': policy['tree_scope'] = 'desktop'
    elif mutation == 'cap': policy['max_tree_elements'] = 1000
    elif mutation == 'extra_handle': policy['other_windows_handles'] = [100]
    elif mutation == 'missing_scope': del policy['tree_scope']
    with pytest.raises(ComputerError, match='snapshot_policy_invalid'):
        m.verify_snapshot_policy(policy, 900, target)


@pytest.mark.parametrize('mutation', [None, 'failed', 'truncated', 'wrong_cap', 'oversized'])
def test_public_tree_reader_is_limited_to_approved_find_hwnd(monkeypatch, tmp_path, mutation):
    import sys
    from agent_service import windows_mcp_worker as worker
    calls = []
    state = SimpleNamespace(status=True, truncated=False, element_limit=500,
                            semantic_tree_to_string=lambda: '(60,40) check box "safe" [action:click]')
    if mutation == 'failed': state.status = False
    elif mutation == 'truncated': state.truncated = True
    elif mutation == 'wrong_cap': state.element_limit = 1000
    elif mutation == 'oversized': state.semantic_tree_to_string = lambda: 'x' * (m.LIMIT + 1)
    def get_state(hwnd, others, *, use_dom):
        calls.append((hwnd, others, use_dom))
        return state
    monkeypatch.setitem(sys.modules, 'windows_mcp.desktop.service', SimpleNamespace(
        Desktop=lambda: SimpleNamespace(tree=SimpleNamespace(get_state=get_state))))
    verifications = []
    monkeypatch.setattr(worker, 'verify_snapshot_policy', lambda *args: verifications.append(args))
    policy = {'schema': 2, 'tree_scope': 'owned_find_hwnd_v1', 'max_tree_elements': 500}
    if mutation is None:
        assert worker.scoped_snapshot(tmp_path, {'hwnd': 900, 'control': {}}, policy).startswith('UI Tree:')
        assert len(verifications) == 2
        saved = json.loads((tmp_path / 'snapshot.json').read_text())
        assert saved['arguments'] == {'active_window_handle': 900, 'other_windows_handles': [], 'use_dom': False}
    else:
        with pytest.raises(ComputerError):
            worker.scoped_snapshot(tmp_path, {'hwnd': 900, 'control': {}}, policy)
    assert calls == [(900, [], False)]
    assert not (tmp_path / 'mcp-intent.json').exists()


def test_runtime_change_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(m, 'RUNTIME', tmp_path)
    monkeypatch.setattr(m, 'PYTHON', tmp_path / 'python.exe')
    with pytest.raises(ComputerError, match='runtime_mismatch'):
        m.verify_runtime()


@pytest.fixture
def native_window(monkeypatch):
    import sys
    from agent_service import windows_access as access
    window = {'hwnd': 100, 'pid': 200, 'created': 'process-start', 'image': 'application.exe',
              'class_name': 'MainWindow', 'profile': 'observe_only', 'title': 'Application'}
    children = []
    owner = []
    monkeypatch.setattr(access.uia, '_identity', lambda hwnd: deepcopy(window))
    monkeypatch.setattr(access, '_owned', lambda candidate, root: candidate in children)
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(
        GetWindow=lambda hwnd, flag: 123 if owner else 0,
        EnumWindows=lambda visit, data: [visit(candidate, data) for candidate in children],
        IsWindowVisible=lambda hwnd: True, GetClassName=lambda hwnd: 'UnknownDialog'))
    return window, children, owner


@pytest.mark.parametrize('kind', ['CheckBox', 'RadioButton', 'TabItem'])
def test_general_window_scope_is_native_bound_without_application_special_cases(native_window, control, kind):
    control['type'] = kind
    window, _, _ = native_window
    policy = m.snapshot_policy(100, control)
    assert policy == {'schema': 3, 'max_tree_elements': 500, 'tree_scope': 'native_window_hwnd_v1',
                      'window': window}
    # A deserialized policy is still subject to live identity/ownership checks.
    assert m.verify_snapshot_policy(json.loads(json.dumps(policy)), 100, control) == policy


@pytest.mark.parametrize('mutation', ['hwnd', 'pid', 'created', 'image', 'class_name', 'title',
    'scope', 'budget', 'bool_budget', 'extra_handle', 'owned_target', 'owned_popup', 'dialog_target'])
def test_general_scope_denies_changed_identity_or_hidden_dialogs(native_window, control, mutation):
    window, children, owner = native_window
    policy = m.snapshot_policy(100, control)
    if mutation in {'hwnd', 'pid', 'created', 'image', 'class_name', 'title'}:
        window[mutation] = 999 if mutation in {'hwnd', 'pid'} else 'changed'
    elif mutation == 'scope': policy['tree_scope'] = 'desktop'
    elif mutation == 'budget': policy['max_tree_elements'] = 1000
    elif mutation == 'bool_budget': policy['max_tree_elements'] = True
    elif mutation == 'extra_handle': policy['other_windows_handles'] = [901]
    elif mutation == 'owned_target': control['owner_hwnd'] = 100
    elif mutation == 'owned_popup': children.append(901)
    elif mutation == 'dialog_target': owner.append(123)
    with pytest.raises(ComputerError, match='snapshot_policy_invalid'):
        m.verify_snapshot_policy(json.loads(json.dumps(policy)), 100, control)


@pytest.mark.parametrize('kind', ['unknown_popup', 'owned_window'])
def test_general_scope_does_not_fallback_after_new_blocking_window(native_window, control, kind):
    _, children, owner = native_window
    (children if kind == 'unknown_popup' else owner).append(901)
    with pytest.raises(ComputerError, match='snapshot_policy_invalid'):
        m.snapshot_policy(100, control)


@pytest.mark.parametrize('schema', [1, 2, 3])
def test_snapshot_preparation_preserves_legacy_transport_and_avoids_desktop_for_scoped_policy(
        monkeypatch, tmp_path, schema):
    import asyncio
    import sys
    from agent_service import windows_mcp_worker as worker
    calls, scoped = [], []
    request = {'hwnd': 100, 'control': {'name': 'Option'}}
    policy = ({'schema': 1, 'max_tree_elements': 500, 'owner_window': None, 'dialog_window': None}
              if schema == 1 else {'schema': schema, 'tree_scope':
                  'owned_find_hwnd_v1' if schema == 2 else 'native_window_hwnd_v1'})
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(
        GetWindowText=lambda hwnd: 'Application', GetWindowRect=lambda hwnd: (1, 2, 300, 400)))
    monkeypatch.setattr(worker, 'scoped_snapshot', lambda *args: scoped.append(args) or 'UI Tree: scoped')
    async def call(*args):
        calls.append(args)
        return 'UI Tree: legacy'
    result = asyncio.run(worker.prepare_snapshot(tmp_path, request, json.loads(json.dumps(policy)), call))
    if schema == 1:
        assert result == 'UI Tree: legacy' and not scoped
        assert [row[0] for row in calls] == ['WaitFor', 'Snapshot']
        assert calls[1][1]['region'] == [1, 2, 300, 400]
    else:
        assert result == 'UI Tree: scoped' and not calls
        assert scoped == [(tmp_path, request, policy)]


@pytest.mark.parametrize('mutation', [None, 'failed', 'truncated', 'wrong_cap', 'new_popup', 'changed_process'])
def test_general_public_reader_keeps_one_hwnd_and_500_elements(native_window, control, monkeypatch, tmp_path, mutation):
    import sys
    from agent_service import windows_mcp_worker as worker
    policy = m.snapshot_policy(100, control)
    window, children, _ = native_window
    calls = []
    def get_state(hwnd, others, *, use_dom):
        calls.append((hwnd, others, use_dom))
        if mutation == 'new_popup': children.append(901)
        if mutation == 'changed_process': window['created'] = 'restarted'
        return SimpleNamespace(status=mutation != 'failed', truncated=mutation == 'truncated',
            element_limit=1000 if mutation == 'wrong_cap' else 500,
            semantic_tree_to_string=lambda: '(60,40) check box "区分大小写" [action:toggle]')
    monkeypatch.setitem(sys.modules, 'windows_mcp.desktop.service', SimpleNamespace(
        Desktop=lambda: SimpleNamespace(tree=SimpleNamespace(get_state=get_state))))
    if mutation is None:
        assert m.match_snapshot(worker.scoped_snapshot(tmp_path, {'hwnd': 100, 'control': control}, policy), control) == [60, 40]
    else:
        with pytest.raises(ComputerError):
            worker.scoped_snapshot(tmp_path, {'hwnd': 100, 'control': control}, policy)
    assert calls == [(100, [], False)]
    assert not (tmp_path / 'wait.json').exists()
    assert not (tmp_path / 'mcp-intent.json').exists()


@pytest.mark.parametrize('seconds', [True, 0, -1, 31, float('inf'), float('nan')])
def test_action_phase_budget_has_finite_preparation_limit(tmp_path, seconds):
    with pytest.raises(ComputerError, match='timeout_invalid'):
        m.ActionBudget(tmp_path, seconds)


def test_action_phase_budget_reserves_readback_once_without_moving_absolute_limit(tmp_path, monkeypatch):
    clock = {'now': 100.0}
    monkeypatch.setattr(m.time, 'monotonic', lambda: clock['now'])
    budget = m.ActionBudget(tmp_path, 30)
    assert budget.deadline == 130 and budget.absolute_deadline == 154
    clock['now'] = 129
    budget.begin_effect()
    assert budget.deadline == 153 and budget.absolute_deadline == 154
    proof = json.loads((tmp_path / 'mcp-phase-budget.json').read_text())
    assert proof['prepare_elapsed_seconds'] == 29
    assert proof['completion_policy'] == 'combined_action_and_native_readback'
    assert proof['completion_seconds'] == 24 and proof['total_limit_seconds'] == 54
    clock['now'] = 130
    with pytest.raises(ComputerError, match='cancelled_or_timeout'):
        budget.begin_effect()
    assert budget.deadline == 153


@pytest.mark.parametrize('elapsed', [30, 31, 100])
def test_expired_preparation_cannot_borrow_completion_budget(tmp_path, monkeypatch, elapsed):
    clock = {'now': 100.0}
    monkeypatch.setattr(m.time, 'monotonic', lambda: clock['now'])
    budget = m.ActionBudget(tmp_path, 30)
    clock['now'] += elapsed
    with pytest.raises(ComputerError, match='cancelled_or_timeout'):
        budget.begin_effect()
    assert budget.deadline == 130 and not budget.completion_started
    assert not (tmp_path / 'mcp-phase-budget.json').exists()


@pytest.mark.parametrize('kind', ['mcp_act', 'mcp_observe', 'mcp_unknown', 'native_act'])
def test_only_exact_mcp_action_receives_bounded_completion_allowance(kind):
    request = {'op': 'act', 'provider': m.PROVIDER_BINDING}
    if kind == 'mcp_observe': request['op'] = 'observe'
    elif kind == 'mcp_unknown': request['provider'] = {**m.PROVIDER_BINDING, 'version': 'changed'}
    elif kind == 'native_act': request.pop('provider')
    assert m.supervisor_seconds(request, 30) == (54 if kind == 'mcp_act' else 30)


@pytest.mark.parametrize('bad', [SimpleNamespace(is_error=True, content=[]),
    SimpleNamespace(is_error=False, content=[SimpleNamespace(type='image')]),
    SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text='x' * (m.LIMIT + 1))])])
def test_mcp_error_or_unrequested_image_is_not_success(bad):
    with pytest.raises(ComputerError):
        text_result(bad)


def test_text_content_preserved():
    assert text_result(SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text='ok')])) == 'ok'


def test_real_fastmcp_array_and_localized_control_type(control):
    raw = json.dumps(['UI Tree:\n└── (60,40) 复选框 "区分大小写"  [action: click]  [toggle:off]'])
    parsed = text_result(SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text=raw)]))
    assert m.match_snapshot(parsed, control) == [60, 40]


def test_duplicate_popup_representation_same_physical_point(control):
    line = '(60,40) 复选框 "区分大小写"  [action: click]'
    assert m.match_snapshot(line + '\n' + line, control) == [60, 40]


@pytest.mark.parametrize('raw', ['[]', '[{}]', '[["nested"]]'])
def test_mixed_upstream_payload_rejected(raw):
    with pytest.raises(ComputerError):
        text_result(SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text=raw)]))


@pytest.mark.skipif(not m.PYTHON.is_file(), reason='optional isolated MCP runtime not installed')
def test_installed_mcp_sdk_result_contract():
    import subprocess
    result = subprocess.run([str(m.PYTHON), '-B', '-c',
        "from mcp.types import CallToolResult, TextContent; "
        "from agent_service.windows_mcp_worker import text_result; "
        "r=CallToolResult(content=[TextContent(type='text',text='sdk-result')],is_error=False); "
        "assert text_result(r)=='sdk-result'"], cwd=m.ROOT, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode('utf-8', errors='replace')


def test_waiting_cancelled_before_dispatch(tmp_path):
    reader = m.McpReader(tmp_path / 'mcp', check=lambda: (_ for _ in ()).throw(ComputerError('user_cancelled')))
    with pytest.raises(ComputerError, match='user_cancelled'):
        reader._wait('ready.json')
    assert not reader.used


def test_bound_action_cannot_replay_or_change(tmp_path, control):
    reader = m.McpReader(tmp_path)
    reader.bound = {'hwnd': 12, 'control': control, 'point': [60, 40], 'action': 'toggle'}
    reader.used = True
    with pytest.raises(ComputerError, match='binding_changed'):
        reader.perform_bound(12, deepcopy(reader.bound), 'toggle', '1')


def test_physical_takeover_during_wait_stops_before_success(tmp_path):
    reader = m.McpReader(tmp_path)
    (tmp_path / 'result.json').write_text(json.dumps({'ok': True}), encoding='utf-8')
    reader.monitor = SimpleNamespace(check=lambda: (_ for _ in ()).throw(ComputerError('user_takeover')))
    with pytest.raises(ComputerError, match='user_takeover'):
        reader._wait('result.json', acting=True)


@pytest.mark.parametrize('events,releases', [([(0x201, True)], 1),
    ([(0x201, True), (0x202, True)], 0),
    ([(0x201, True), (0x201, False)], 0),
    ([(0x201, True), (0x202, False)], 0)])
def test_interrupted_click_release_preserves_human_input(monkeypatch, events, releases):
    import sys
    from agent_service.windows_mcp_input import PhysicalInputMonitor
    monitor = object.__new__(PhysicalInputMonitor)
    monitor.left_held = monitor.physical_left = monitor.released_left = False
    sent = []
    monkeypatch.setitem(sys.modules, 'win32api', SimpleNamespace(mouse_event=lambda *args: sent.append(args)))
    for message, injected in events:
        monitor.record_mouse(message, injected)
    monitor.release_owned_input()
    assert sent == [(4, 0, 0, 0, 0)] * releases
