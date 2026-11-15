"""Local input admission: no cloud construction before a Chinese wake word."""
from types import SimpleNamespace
import queue
import pytest
from test_voice_realtime import FakeRuntime,Voice,segment
from agent_service.voice_realtime import RealtimeConversation
from agent_service.voice_wake import WakeConversation,WakeSettings,wake_readiness,verify_model


class Detector:
    def __init__(self,words=()):self.words=set(words);self.calls=0;self.elapsed=0
    def detect(self,*args):self.calls+=1;return self.words


def session(words=()):
    calls=[];detector=Detector(words);runtime=FakeRuntime()
    def model(**kwargs):calls.append(True);pytest.fail('Unexpected model construction')
    app=WakeConversation(runtime,wake_detector=detector,voice=Voice([]),model_factory=model)
    return app,detector,calls


def test_background_is_not_a_turn_and_never_constructs_cloud_client():
    app,detector,calls=session()
    app.accept(segment())
    assert not app.awake and not app.pending and not app.turns and not calls
    assert app.snapshot()['wake']['rejected_segments']==1 and detector.calls==1


def test_wake_keeps_whole_question_then_continuation_needs_no_repeat_keyword():
    app,detector,calls=session({'贾维斯'});whole=segment()
    app.accept(whole);detector.words=set();following=segment()
    app.accept(following)
    assert app.awake and list(app.pending)==[whole,following] and not calls


def test_sleep_clears_only_unsent_inputs_and_rewake_opens_again(monkeypatch):
    from agent_service import voice_wake
    clock=[100.0];monkeypatch.setattr(voice_wake.time,'monotonic',lambda:clock[0])
    app,detector,calls=session({'贾维斯'});app.accept(segment())
    old_turn={'state':'failed','preserve':True};app.turns.append(old_turn)
    detector.words={'回到待机'};app.accept(segment())
    assert not app.awake and not app.pending and app.turns==[old_turn]
    clock[0]+=1;detector.words=set();app.accept(segment());assert not app.pending
    clock[0]+=1;detector.words={'贾维斯'};app.accept(segment());assert app.awake and len(app.pending)==1 and not calls


def test_explicit_text_opens_gate_without_local_audio_detection():
    from agent_service.voice_capabilities import ManualQuestion
    app,detector,calls=session();app.accept(ManualQuestion('你好',()))
    assert app.awake and len(app.pending)==1 and not detector.calls and not calls


def test_authorized_assistant_contact_opens_response_gate(monkeypatch):
    app,_,_=session();seen=[]
    def claimed(self,a,b):seen.append((a,b));self.active=SimpleNamespace(row={'origin':'initiative'})
    monkeypatch.setattr(RealtimeConversation,'begin',claimed)
    app.begin(None,{'authorized':True})
    assert app.awake and seen==[(None,{'authorized':True})]


def test_rejected_or_stale_proactive_claim_never_opens_background_gate():
    app,_,calls=session();app.initiative=SimpleNamespace(claim=lambda ready:False)
    app.begin(None,{'stale':True})
    assert not app.awake and app.active is None and not calls


def test_quiet_during_keyword_inference_rejects_its_stale_result():
    app,detector,calls=session()
    def changed_policy(*args):app.standby();return {'贾维斯'}
    detector.detect=changed_policy;app.accept(segment())
    assert not app.awake and not app.pending and app.rejected_stale==1 and not calls


def test_sleep_removes_queued_unsent_questions_and_old_audio_cannot_reopen():
    from agent_service.voice_capabilities import ManualQuestion
    app,detector,calls=session({'贾维斯'});old=segment()
    app.runtime.input_queue.put(ManualQuestion('旧的未派发问题',()))
    app.standby();app.accept(old)
    assert app.runtime.input_queue.empty() and not app.awake and not app.pending and not calls
    assert app.rejected_stale==1 and not detector.calls


def test_recognition_failure_stops_before_cloud_instead_of_falling_back():
    app,detector,calls=session()
    def broken(*args):raise ValueError('voice_wake_local_failed')
    detector.detect=broken;app.runtime.input_queue.put(segment());app.start()
    assert app.done.wait(3) and app.status=='failed' and app.error=='voice_wake_local_failed'
    assert not app.turns and not calls and app.runtime.stops==1


def test_old_profile_does_not_silently_enable_a_microphone(tmp_path,monkeypatch):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    assert not WakeSettings().read()['enabled'] and wake_readiness()['ready']
    WakeSettings().update(enabled=True)
    assert WakeSettings().read()['enabled'] and not wake_readiness()['ready']


def test_missing_or_unreviewed_model_is_rejected(tmp_path):
    with pytest.raises(ValueError,match='missing_or_changed'):verify_model(tmp_path)
