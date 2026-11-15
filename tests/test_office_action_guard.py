"""Headless guard tests with fake Win32 state; no actual desktop is touched."""
from types import SimpleNamespace
import sys

import pytest

from agent_service import windows_access
from agent_service.office_action_guard import OfficeGuard


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    state = {'epoch':1, 'windows':{100:True, 101:True}, 'enabled':True,
             'identity':(3, 42), 'popups':[], 'change_during_scan':False}
    def enumerate_windows(callback, arg):
        for hwnd in state['popups']:
            callback(hwnd, arg)
        if state['change_during_scan']:
            state['epoch'] += 1
    gui = SimpleNamespace(
        IsWindow=lambda hwnd: state['windows'].get(hwnd, False),
        IsWindowEnabled=lambda hwnd: state['enabled'],
        GetAncestor=lambda hwnd, flag: 100,
        IsWindowVisible=lambda hwnd: state.get('visible', {}).get(hwnd, True),
        GetWindow=lambda hwnd, flag: state.get('owners', {}).get(hwnd, 100),
        GetClassName=lambda hwnd: state.get('classes', {}).get(hwnd, 'Dialog'),
        GetWindowLong=lambda hwnd, flag: state.get('styles', {}).get(hwnd, 0),
        GetWindowText=lambda hwnd: state.get('titles', {}).get(hwnd, ''),
        GetWindowRect=lambda hwnd: (0, 0, 100, 100),
        EnumWindows=enumerate_windows)
    process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: state.get('pids', {}).get(hwnd, state['identity']))
    monkeypatch.setitem(sys.modules, 'win32gui', gui)
    monkeypatch.setitem(sys.modules, 'win32process', process)
    monkeypatch.setattr(windows_access, '_input_epoch', lambda: state['epoch'])
    path = tmp_path / 'owned.xlsx'
    document = SimpleNamespace(FullName=str(path))
    app = SimpleNamespace(Hwnd=101, Workbooks=SimpleNamespace(Count=1), ActiveWorkbook=document)
    return state, path, document, app


def make(desktop):
    state, path, document, app = desktop
    return OfficeGuard(app, document, path, False)


def test_input_epoch_change_stops_and_preserves_takeover(desktop):
    guard = make(desktop)
    desktop[0]['epoch'] += 1
    assert not guard.untouched()
    with pytest.raises(ValueError, match='office_action_user_takeover'):
        guard.check()


@pytest.mark.parametrize('style,title,allowed', [(0x80080, '', True), (0, '', False), (0x80080, 'Prompt', False)])
def test_only_same_native_shadow_exception_is_accepted(desktop, style, title, allowed):
    guard = make(desktop)
    state = desktop[0]
    state.update(popups=[102], classes={102: 'KLiteMainWindowShadowBorder'},
                 styles={102: style}, titles={102: title})
    if allowed:
        guard.check()
    else:
        with pytest.raises(ValueError, match='office_action_unexpected_popup'):
            guard.check()


def test_input_change_during_popup_scan_stops(desktop):
    guard = make(desktop)
    desktop[0]['change_during_scan'] = True
    with pytest.raises(ValueError, match='office_action_user_takeover'):
        guard.check()


@pytest.mark.parametrize('change', ['identity', 'closed', 'disabled'])
def test_changed_window_identity_or_status_stops(desktop, change):
    guard = make(desktop)
    state = desktop[0]
    if change == 'identity': state['identity'] = (3, 77)
    elif change == 'closed': state['windows'][100] = False
    else: state['enabled'] = False
    with pytest.raises(ValueError, match='office_action_window_changed'):
        guard.check()


def test_owned_visible_modal_stops_but_unrelated_or_hidden_does_not(desktop):
    guard = make(desktop)
    state = desktop[0]
    state['popups'] = [200]
    state['visible'] = {200:False}
    guard.check()
    state['visible'][200] = True
    state['pids'] = {200:(4, 99)}
    guard.check()
    state['pids'][200] = (4, 42)
    with pytest.raises(ValueError, match='office_action_unexpected_popup'):
        guard.check()


@pytest.mark.parametrize('change', ['owned_path', 'active_path', 'count'])
def test_document_or_active_document_drift_stops(desktop, change):
    guard = make(desktop)
    state, path, document, app = desktop
    if change == 'owned_path': document.FullName = str(path.parent / 'other.xlsx')
    elif change == 'active_path': app.ActiveWorkbook = SimpleNamespace(FullName=str(path.parent / 'other.xlsx'))
    else: app.Workbooks.Count = 2
    with pytest.raises(ValueError, match='office_action_document_changed'):
        guard.check()


def test_word_uses_word_document_collection(desktop):
    state, path, document, _ = desktop
    document.ActiveWindow = SimpleNamespace(Hwnd=101)
    app = SimpleNamespace(Hwnd=101, Documents=SimpleNamespace(Count=1), ActiveDocument=document)
    guard = OfficeGuard(app, document, path, True)
    app.Documents.Count = 2
    with pytest.raises(ValueError, match='office_action_document_changed'):
        guard.check()
