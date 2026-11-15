"""Native Calculator postconditions, without devices or cloud calls."""
from copy import deepcopy
from pathlib import Path
import pytest

from agent_service import dsh_native_calculator as calc
from agent_service import dsh_native_agent_desktop as ad
from agent_service.dsh_native_tasks import _prompt


def state(number='0', expr='', mode='标准 计算器模式'):
    return {'CalculatorResults': '显示为 ' + number, 'CalculatorExpression': '表达式为 ' + expr, 'Header': mode}


CLICK = {'ok': True, 'data': {'action': 'click', 'disposition': {'delivery': 'delivered_unverified'}}}


@pytest.mark.parametrize('button,before,previous,after', [
    ('num1Button', state(), None, state('1')),
    ('num4Button', state('2'), 'num2Button', state('24')),
    ('plusButton', state('38'), 'num8Button', state('38', '38 +')),
    ('num2Button', state('38', '38 +'), 'plusButton', state('2', '38 +')),
    ('num4Button', state('2', '38 +'), 'num2Button', state('24', '38 +')),
    ('equalButton', state('24', '38 +'), 'num4Button', state('62', '38 + 24 =')),
    ('multiplyButton', state('5', '2 + 3 ='), 'equalButton', state('5', '5 ×')),
    ('equalButton', state('4', '5 ×'), 'num4Button', state('20', '5 × 4 =')),
    ('equalButton', state('4', '8 ÷'), 'num4Button', state('2', '8 ÷ 4 =')),
    ('clearButton', state('62', '38 + 24 ='), 'equalButton', state()),
    ('decimalSeparatorButton', state('24'), 'num4Button', state('24.')),
])
def test_button_specific_postcondition(button, before, previous, after):
    assert calc.verified(CLICK, before, after, button, previous)


@pytest.mark.parametrize('button,before,previous,after', [
    ('num0Button', state(), None, state()),
    ('num0Button', state(), None, state('0 ')),
    ('num0Button', state('1.'), 'decimalSeparatorButton', state('1.')),
    ('clearButton', state('5'), 'num5Button', state('0.0')),
    ('num1Button', state(), None, state('9')),
    ('num1Button', state(), None, state('1', '1 +')),
    ('plusButton', state('38'), 'num8Button', state('38', '38 -')),
    ('plusButton', state('38'), 'num8Button', state('99', '38 +')),
    ('clearButton', state('5'), 'num5Button', state('3')),
    ('equalButton', state('24', '38 +'), 'num4Button', state('63', '38 + 24 =')),
    ('equalButton', state('24', '38 +'), 'num4Button', state('62', '39 + 23 =')),
    ('num1Button', state(), None, state('1', mode='科学')),
    ('num4Button', state('2', '38 +'), 'num2Button', state('4', '38 +')),
])
def test_wrong_effect_is_never_verified(button, before, previous, after):
    assert not calc.verified(CLICK, before, after, button, previous)


@pytest.mark.parametrize('button,before,previous', [
    ('equalButton', state('2'), None),
    ('equalButton', state('0', '8 ÷'), 'num0Button'),
    ('num1Button', state('8', '8 +'), None),
    ('plusButton', state('2', '8 +'), 'num2Button'),
    ('decimalSeparatorButton', state('2.3'), 'num3Button'),
    ('percentButton', state('2'), 'num2Button'),
])
def test_unsupported_state_refused_before_dispatch(button, before, previous):
    with pytest.raises(ValueError):
        calc.expected(button, before, previous)


def test_negative_delivery_or_incomplete_capture():
    assert not calc.verified({'ok': False}, state(), state('1'), 'num1Button', None)
    with pytest.raises(ValueError, match='incomplete'):
        calc.state({'ok': True, 'data': {'complete': False}})


@pytest.mark.parametrize('native_id', ['HistoryButton', 'ClearMemoryButton', 'Close', 'NormalAlwaysOnTopButton', 'percentButton'])
def test_non_arithmetic_buttons_denied(native_id):
    assert not calc.button({'role': 'button', 'available_actions': ['Click'], 'native_id': {'kind': 'automation_id', 'value': native_id}})


def test_new_scope_prompt_keeps_original_contract(tmp_path):
    old = {'schema': 2, 'windows': [], 'capability_profile': {'execution_mode': 'foreground_allowed'}}
    new = {**old, 'schema': 3}
    assert '没有click/type/press权限' in _prompt('task', [], tmp_path, agent_desktop_scope=old)
    prompt = _prompt('task', [], tmp_path, agent_desktop_scope=new)
    assert '仅desktop_click' in prompt and '未知' not in prompt  # explicit UNKNOWN contract below
    assert 'UNKNOWN' in prompt and '没有click/type/press权限' not in prompt
    assert ad.scope_tools(old) == ad.TOOLS and ad.scope_tools(new)[-1] == 'desktop_click'


@pytest.mark.parametrize('text', ['1,2', '12,34', '1,,000', '1.2,000'])
def test_malformed_grouping_is_not_a_number(text):
    with pytest.raises(ValueError):
        calc.numeric(text)


@pytest.fixture
def guarded(tmp_path, monkeypatch):
    from test_dsh_native_agent_desktop import payload, finish, raw
    window = {'id': 'w-123', 'title': '计算器', 'app_name': 'CalculatorApp.exe', 'pid': 42, 'process_instance': '42@1000'}
    resource = {'hwnd': 124, 'surface_hwnd': 123, 'title': '计算器', 'pid': 42, 'created': '1000',
                'image': 'calculator-fixture', 'class_name': 'Windows.UI.Core.CoreWindow', 'profile': 'calculator'}
    monkeypatch.setattr(ad, 'runtime_identity', lambda: {'path': str(ad.BINARY.resolve()), 'sha256': ad.BINARY_SHA, 'size': 4037120})
    monkeypatch.setattr(ad, '_resource_windows', lambda windows: [deepcopy(resource)])
    monkeypatch.setattr(ad, 'discover_windows', lambda home=None: [deepcopy(window)])
    monkeypatch.setattr(calc, 'resource_shape', lambda w, r: r == resource)
    monkeypatch.setattr(calc, 'live_resource', lambda w, expected=None: deepcopy(resource))
    scope = ad.prepare_scope('计算1并保存核验结果', [window], observation_profile=ad.CALCULATOR_PROFILE, execution_mode='foreground_allowed')
    run = tmp_path / 'run';run.mkdir()
    session = ad.new_session(run, scope, scope['task'])
    node = {'ref_id': '@snap1:e1', 'name': '一', 'role': 'button',
            'native_id': {'kind': 'automation_id', 'value': 'num1Button'}, 'available_actions': ['Click'], 'states': [], 'children': []}
    mapping = {'inner': {'@e1': {**{k: node[k] for k in ['name', 'role', 'native_id']}, 'pid': 42,
        'process_instance': '42@1000', 'source_app': window['app_name'], 'source_window_id': window['id'], 'source_window_title': window['title']}}, 'counter': 1}
    refpath = Path(session.config['home']) / 'snapshots/snap1/refmap.json';refpath.parent.mkdir(parents=True)
    import json
    refpath.write_text(json.dumps(mapping), encoding='utf8')
    current = {'number': '0'}
    def snapshot(root=False):
        tree = deepcopy(node) if root else {'role': 'window', 'name': '计算器', 'children': [deepcopy(node), *[
            {'role': 'statictext', 'name': value, 'native_id': {'kind': 'automation_id', 'value': key}, 'children': []}
            for key, value in state(current['number']).items()]]}
        return {'ok': True, 'data': {'window': {'id': window['id'], 'title': window['title']}, 'app': window['app_name'],
                'snapshot_id': 'snap1', 'complete': True, 'tree': tree}}
    monkeypatch.setattr(ad, '_cli', lambda args, home: snapshot('--root' in args))
    args = {'window_id': window['id'], 'interactive_only': False}
    assert session.tool_call(payload('before', 'desktop_snapshot', args, 's')) == {'ok': True}
    assert finish(session, 'desktop_snapshot', args, 's', snapshot())['verified']
    return session, current, payload, finish


def test_guard_reconciles_click_and_detects_historical_tampering(guarded):
    import json
    session, current, payload, finish = guarded
    args = {'ref_id': '@snap1:e1'}
    assert session.tool_call(payload('before', 'desktop_click', args, 'one')) == {'ok': True}
    current['number'] = '1'
    assert finish(session, 'desktop_click', args, 'one', CLICK)['verified']
    assert session.tool_call({'phase': 'final'})['ok']
    result = ad.inspect_agent_desktop(session.run_root)
    assert result['metrics']['verified_actions'] == 1 and result['calculator_previous'] == 'num1Button'
    path = session.root / 'one/post-calculator-snapshot.json'
    value = json.loads(path.read_text('utf8'))
    value['data']['tree']['children'][1]['name'] = '显示为 9'
    path.write_text(json.dumps(value), encoding='utf8')
    with pytest.raises(ValueError):
        ad.inspect_agent_desktop(session.run_root)


def test_unknown_click_locks_every_future_call(guarded):
    session, current, payload, finish = guarded
    args = {'ref_id': '@snap1:e1'}
    assert session.tool_call(payload('before', 'desktop_click', args, 'one')) == {'ok': True}
    current['number'] = '9'
    result = finish(session, 'desktop_click', args, 'one', CLICK)
    assert result['unknown'] is True and result['verified'] is False
    denied = session.tool_call(payload('before', 'desktop_click', args, 'two'))
    assert denied['ok'] is False and 'unknown_locked' in denied['error']
    assert not (session.root / 'two/actual.json').exists()


def test_window_change_before_click_cannot_dispatch(guarded, monkeypatch):
    session, current, payload, finish = guarded
    monkeypatch.setattr(ad, 'discover_windows', lambda home=None: [])
    denied = session.tool_call(payload('before', 'desktop_click', {'ref_id': '@snap1:e1'}, 'one'))
    assert denied['ok'] is False and 'window_changed' in denied['error']
    assert not (session.root / 'one/actual.json').exists()


def test_bound_native_identity_never_enumerates_unrelated_windows(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import sys
    from agent_service import computer_uia as uia
    window = {'id': 'w-123'}
    row = {'hwnd': 124, 'surface_hwnd': 123}
    monkeypatch.setattr(calc, 'resource_shape', lambda w, r: r == row)
    monkeypatch.setattr(uia, '_native', lambda: nullcontext())
    monkeypatch.setattr(uia, '_recheck', lambda r: {'hwnd': 124})
    monkeypatch.setattr(uia, 'list_windows', lambda: pytest.fail('unexpected broad enumeration'))
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetAncestor=lambda hwnd, flag: 123))
    assert calc.native_resource(window, row) == row
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetAncestor=lambda hwnd, flag: 999))
    with pytest.raises(ValueError, match='unbound'):
        calc.native_resource(window, row)


def test_discovery_worker_keeps_old_gui_protocol_readonly():
    window = {'id': 'w-123', 'title': '计算器', 'app_name': 'CalculatorApp.exe', 'pid': 42, 'process_instance': '42@1000'}
    assert calc.worker_arguments(window) == (window, None)
    assert calc.worker_arguments({'window': window, 'expected': {'hwnd': 124}}) == (window, {'hwnd': 124})
    with pytest.raises(ValueError):
        calc.worker_arguments({**window, 'action': 'click'})
