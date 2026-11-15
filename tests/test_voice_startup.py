"""Startup must not open a mic, replay an uncertain synthesis or overlap conversation."""
from types import SimpleNamespace
import threading
import pytest

from agent_service import voice_cloud,voice_startup_audio as audio
from agent_service.voice_startup import StartupPresentation


@pytest.fixture
def permit(monkeypatch):
    monkeypatch.setattr(voice_cloud,'read_permission',lambda:None)
    monkeypatch.setattr(voice_cloud,'pending_voice_reservations',lambda:[])


class Voice:
    calls=0
    def __init__(self):self.last_tts=None;self.closed=False
    def synthesize(self,text,**kwargs):
        type(self).calls+=1;self.last_tts={'state':'pending'}
        yield b'\x01\x00'*2400
        self.last_tts={'state':'settled','request_id':'test','charged_micro':1}
    def close(self):self.closed=True


def test_completed_cache_new_instance_no_new_synthesis_and_tamper_rejected(tmp_path,permit):
    Voice.calls=0
    p,receipt,hit=audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Voice)
    assert not hit and receipt['pcm_bytes']==4800 and Voice.calls==1
    assert audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Voice)[2]
    assert Voice.calls==1
    p.write_bytes(b'\x02\x00'*2400)
    with pytest.raises(ValueError,match='cache_changed'):
        audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Voice)
    assert Voice.calls==1


def test_uncertain_generation_never_retries(tmp_path,permit):
    class Unknown(Voice):
        def synthesize(self,*args,**kwargs):
            type(self).calls+=1;self.last_tts={'state':'unknown'}
            raise ValueError('uncertain transport')
            yield
    Unknown.calls=0
    with pytest.raises(ValueError,match='uncertain transport'):
        audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Unknown)
    with pytest.raises(ValueError,match='prior_generation_unfinished'):
        audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Unknown)
    assert Unknown.calls==1 and not list(tmp_path.rglob('complete.json'))


def test_two_concurrent_launches_only_one_synthesis(tmp_path,permit):
    entered=threading.Event();release=threading.Event();result=[]
    class Waiting(Voice):
        def synthesize(self,*args,**kwargs):
            entered.set();assert release.wait(3)
            yield from super().synthesize(*args,**kwargs)
    Waiting.calls=0
    thread=threading.Thread(target=lambda:result.append(audio.cached_greeting('你好',lambda:False,
        cache_dir=tmp_path,voice_factory=Waiting)))
    thread.start();assert entered.wait(3)
    try:
        with pytest.raises(ValueError,match='prior_generation_unfinished'):
            audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Waiting)
    finally:release.set();thread.join(3)
    assert Waiting.calls==1 and len(result)==1


def test_stop_before_dispatch_no_claim_and_skip_after_dispatch_keeps_complete_cache(tmp_path,permit):
    with pytest.raises(ValueError,match='cancelled'):
        audio.cached_greeting('你好',lambda:True,cache_dir=tmp_path,voice_factory=Voice)
    assert not list(tmp_path.rglob('claim.json'))
    stopped=threading.Event()
    class Finishing(Voice):
        def synthesize(self,*args,**kwargs):
            self.last_tts={'state':'pending'};stopped.set()
            assert not self.stop(),'Already dispatched accounting must finish'
            yield b'\x01\x00'*24
            self.last_tts={'state':'settled'}
    assert audio.cached_greeting('你好',stopped.is_set,cache_dir=tmp_path,voice_factory=Finishing)[1]['tts_call']['state']=='settled'


def test_existing_unknown_blocks_new_cache(tmp_path,permit,monkeypatch):
    monkeypatch.setattr(voice_cloud,'pending_voice_reservations',lambda:[{'unknown':True}])
    with pytest.raises(ValueError,match='prior_effect_unknown'):
        audio.cached_greeting('新开场',lambda:False,cache_dir=tmp_path,voice_factory=Voice)
    assert not list(tmp_path.rglob('claim.json'))


def test_quiet_and_disabled_startup_do_not_construct_a_window_or_audio_thread():
    for spoken,quiet in [(False,False),(True,True)]:
        show=StartupPresentation(object(),object(),dict(enabled=False,greeting_enabled=spoken),{},
            target=lambda:None,finish=lambda:None,quiet=lambda:quiet)
        show.begin()
        assert show.window is None and show.thread is None and not show.busy and show.phase=='done'


def test_preferences_persist_and_cache_identity_changes_with_text(tmp_path):
    settings=audio.StartupSettings(tmp_path/'startup.json')
    settings.update(enabled=False,greeting_enabled=False,greeting='早上好')
    current=audio.StartupSettings(settings.path).read()
    assert not current['enabled'] and not current['greeting_enabled'] and current['greeting']=='早上好'
    assert audio.greeting_identity('早上好')[0]!=audio.greeting_identity('晚上好')[0]


@pytest.mark.parametrize('busy,overlay',[(True,None),(False,object())])
def test_start_blocks_microphone_until_startup_worker_and_overlay_finished(busy,overlay):
    from agent_service.voice_realtime_window import RealtimeWindow
    opened=[];messages=[]
    ui=RealtimeWindow.__new__(RealtimeWindow)
    ui.memory_management_pending=False;ui.memory_manager=None
    ui.engine=SimpleNamespace(start=lambda:opened.append(True));ui.closing=False
    ui.startup=SimpleNamespace(busy=busy,window=overlay);ui.status=SimpleNamespace(set=messages.append)
    ui.start()
    assert not opened and '开场' in messages[0]


def test_close_during_dispatched_greeting_waits_for_accounting_instead_of_destroying_root():
    from agent_service.voice_realtime_window import RealtimeWindow
    release=threading.Event();entered=threading.Event();destroyed=[]
    show=StartupPresentation(object(),object(),{}, {},target=lambda:None,finish=lambda:None)
    def dispatched():entered.set();assert release.wait(3)
    show.thread=threading.Thread(target=dispatched);show.thread.start();assert entered.wait(3)
    ui=RealtimeWindow.__new__(RealtimeWindow)
    ui.startup=show;ui.avatar=None;ui.engine=None
    ui.memory_manager=None
    ui.prepare_thread=SimpleNamespace(is_alive=lambda:False)
    ui.root=SimpleNamespace(destroy=lambda:destroyed.append(True))
    try:
        ui.close()
        assert ui.closing and show.cancel.is_set() and show.busy and not destroyed
    finally:release.set();show.thread.join(3)


def test_cached_playback_stop_closes_output_and_preserves_cache(tmp_path,permit,monkeypatch):
    from agent_service.voice_cloud import VoiceCloudError
    from agent_service import voice_companion
    class TwoBlocks(Voice):
        def synthesize(self,*args,**kwargs):
            self.last_tts={'state':'pending'}
            yield b'\x01\x00'*4800
            self.last_tts={'state':'settled'}
    audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=TwoBlocks)
    import sounddevice as sd
    stopped=threading.Event();closed=[]
    class Stream:
        def __init__(self,**kwargs):pass
        def start(self):pass
        def write(self,block):stopped.set();return False
        def stop(self):pass
        def close(self):closed.append(True)
    monkeypatch.setattr(sd,'query_devices',lambda index:{'name':'test speaker'})
    monkeypatch.setattr(sd,'RawOutputStream',Stream)
    # The original player checks stop at every 100ms write boundary.
    with pytest.raises(VoiceCloudError,match='voice_cancelled'):
        audio.play_greeting('你好',{'output_id':1,'output_name':'test speaker'},stopped.is_set,cache_dir=tmp_path)
    assert closed and audio.cached_greeting('你好',lambda:False,cache_dir=tmp_path,voice_factory=Voice)[2]
