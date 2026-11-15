from types import SimpleNamespace

import pytest

from agent_service.voice_realtime_window import RealtimeWindow
from agent_service.voice_memory_panel import MemoryPanel,display_time


@pytest.mark.parametrize('pending,manager',[(True,None),(False,object())])
def test_management_blocks_manual_and_automatic_voice_admission(pending,manager):
    ui=RealtimeWindow.__new__(RealtimeWindow)
    ui.memory_management_pending=pending;ui.memory_manager=manager
    # Any access beyond the admission guard would fail this fixture.
    ui.start();ui.start(auto=True);ui.send_question()


def test_return_from_management_discards_cached_engine_and_keeps_mic_stopped(monkeypatch):
    from agent_service import voice_realtime_window as module
    prepared=[]
    class Thread:
        def __init__(self,target,daemon):self.target=target
        def start(self):prepared.append(self.target)
    monkeypatch.setattr(module.threading,'Thread',Thread)
    ui=RealtimeWindow.__new__(RealtimeWindow);ui.closing=False
    ui.engine=SimpleNamespace(history=['old excluded data']);ui.runtime=object();ui.memory=object();ui.expression=object()
    ui.prepare=lambda:None;ui.start_button=ui.resume_check=SimpleNamespace(configure=lambda **kwargs:None)
    ui.status=SimpleNamespace(set=lambda value:None)
    ui.memory_panel_closed()
    assert ui.engine is None and ui.runtime is None and ui.memory is None
    assert ui.management_return and ui.auto_wake_started and len(prepared)==1


def test_archive_export_never_overwrites_existing_user_file(monkeypatch,tmp_path):
    from tkinter import filedialog
    target=tmp_path/'personal.json';target.write_text('original-user-file')
    monkeypatch.setattr(filedialog,'asksaveasfilename',lambda **kwargs:str(target))
    panel=MemoryPanel.__new__(MemoryPanel);panel.window=None
    panel.memory=SimpleNamespace(request=lambda operation:{'records':['fixture']})
    panel.submit=lambda operation,success:operation()
    with pytest.raises(FileExistsError):panel.export()
    assert target.read_text()=='original-user-file'


def test_memory_time_uses_beijing_day_and_does_not_guess_missing_timezone():
    assert display_time('2026-11-14T20:40:00+00:00')=='2026-11-15 04:40'
    assert '未标时区' in display_time('2026-11-14T20:40:00')
    assert display_time('old unknown time')=='old unknown time'


def test_refresh_reselects_current_record_and_clears_stale_details():
    panel=MemoryPanel.__new__(MemoryPanel)
    panel.selection={'seq':2};panel.health_warning='';log=[];selected=[]
    panel.tree=SimpleNamespace(get_children=lambda:('2',),delete=lambda *a:None,insert=lambda *a,**k:None,
        selection_set=selected.append)
    panel.details=SimpleNamespace(configure=lambda **k:None,delete=lambda *a:log.append('details-cleared'))
    panel.correction=SimpleNamespace(delete=lambda *a:log.append('editor-cleared'))
    panel.show_selected=lambda:log.append(('updated',panel.items['2']['action']))
    panel.status=SimpleNamespace(set=lambda text:None)
    item=dict(seq=2,action='exclude',original_user='original',recorded_at='2026-11-15T00:00:00+00:00',source='voice')
    panel.loaded(dict(items=[item],next_before=None,total_records=1))
    assert selected==['2'] and log==['details-cleared','editor-cleared',('updated','exclude')]
