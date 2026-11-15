"""Main desktop voice wiring; synthetic widgets, no audio/ASR/API calls."""
from types import SimpleNamespace

import pytest

from agent_service import voice_bridge_panel as voice_ui
from test_history_resume_gui import desktop, _button, _Process


def cells(function):
    return dict(zip(function.__code__.co_freevars,
                    (cell.cell_contents for cell in function.__closure__)))


@pytest.fixture
def connected(desktop, monkeypatch):
    opened = []
    class VoicePanel:
        def __init__(self, root, **kwargs):
            self.root, self.arguments, self.closed = root, kwargs, False
            self.lifts = 0
            self.window = SimpleNamespace(lift=self.lift)
            opened.append(self)
        def lift(self):
            self.lifts += 1
        def close(self):
            self.closed = True
    monkeypatch.setattr(voice_ui, 'VoiceBridgePanel', VoicePanel)
    button = _button('语音输入／本地播报…')
    button.invoke()
    p = opened[0]
    binding = cells(p.arguments['stop_task'])
    binding['windows_panel'].stage_panel = SimpleNamespace(running=False)
    return desktop, opened, p, binding, button


def test_main_voice_button_binds_real_draft_status_and_opens_only_once(connected):
    (root, _task, _state, _tree, _original), opened, p, binding, button = connected
    assert p.root is root and not _Process.created
    assert callable(p.arguments['on_draft_changed'])
    assert p.arguments['draft'].widget.options.get('height') == 6
    assert isinstance(p.arguments['get_status'](), str)
    assert not p.arguments['busy']()
    button.invoke()
    assert opened == [p] and p.lifts == 1
    p.close()
    button.invoke()
    assert len(opened) == 2 and opened[1] is not p


def test_busy_covers_existing_task_and_windows_stage(connected):
    _desktop, _opened, p, binding, _button_ = connected
    binding['active']['kind'] = 'windows_task'
    assert p.arguments['busy']()
    binding['active']['kind'] = None
    binding['windows_panel'].running = True
    assert p.arguments['busy']()
    binding['windows_panel'].running = False
    binding['windows_panel'].stage_panel.running = True
    assert p.arguments['busy']()


@pytest.mark.parametrize('busy_source', ['pending', 'goal_panel', 'office_actions'])
def test_busy_covers_source_selection_and_other_independent_panels(connected, busy_source):
    _desktop, _opened, p, _binding, _button_ = connected
    binding = cells(p.arguments['busy'])
    assert not p.arguments['busy']()
    if busy_source == 'pending':
        binding['source_choice']['pending'] = True
    else:
        binding[busy_source].running = True
    assert p.arguments['busy']()


def test_voice_stop_dispatches_original_windows_and_goal_cancel(connected, monkeypatch):
    _desktop, _opened, p, binding, _button_ = connected
    seen = []
    monkeypatch.setattr(binding['windows_panel'], 'stop', lambda: seen.append('windows'))
    monkeypatch.setattr(binding['goal_panel'], 'stop', lambda: seen.append('goal'))
    binding['active']['kind'] = 'windows_task'
    p.arguments['stop_task']()
    binding['active']['kind'] = 'computer_goal'
    p.arguments['stop_task']()
    stage = binding['windows_panel'].stage_panel
    stage.running = True
    stage.stop = lambda: seen.append('stage')
    p.arguments['stop_task']()
    assert seen == ['windows', 'goal', 'stage']
    assert not _Process.created


@pytest.mark.parametrize('kind,target,method', [
    ('mixed_task', 'mixed_panel', 'stop'),
    ('office_task_chain', 'office_chain', 'cancel'),
    ('office_task_planning', 'office_task_entry', 'cancel'),
    ('computer', 'computer_panel', 'stop'),
])
def test_voice_stop_dispatches_other_existing_task_controllers(connected, monkeypatch,
                                                             kind, target, method):
    _desktop, _opened, p, binding, _button_ = connected
    seen = []
    monkeypatch.setattr(binding[target], method, lambda: seen.append(target))
    binding['active']['kind'] = kind
    p.arguments['stop_task']()
    assert seen == [target] and not _Process.created


def test_voice_stop_uses_office_action_event_without_research_fallback(connected, monkeypatch):
    _desktop, _opened, p, binding, _button_ = connected
    action_panel = binding['office_actions']
    seen = []
    monkeypatch.setattr(action_panel.stop, 'set', lambda: seen.append('office_actions'))
    action_panel.running = True
    assert binding['active']['kind'] is None
    p.arguments['stop_task']()
    assert seen == ['office_actions'] and not _Process.created
