"""Endpoint decisions, queue cancellation and actual Capture PCM boundaries."""
from pathlib import Path
from types import SimpleNamespace
import json,queue,threading,time
import numpy as np
import pytest
from agent_service.voice_turn_end import TurnEndGate,SmartTurnModel,verify_model,MODEL_REVISION,MODEL_SHA256,MODEL_DIRECTORY


class Model:
    def __init__(self,probability=.9):self.probability=probability;self.calls=[];self.release=threading.Event();self.release.set();self.block=False;self.fail=False
    def predict(self,pcm):
        self.calls.append(pcm)
        if self.block:self.release.wait(3)
        if self.fail:raise ValueError('model fixture failed')
        return {'probability':self.probability,'elapsed_ms':.1}
    def cancel(self):self.release.set()


@pytest.fixture
def gate():
    model=Model();value=TurnEndGate(model_factory=lambda:model)
    # Pin the historical policy for these worker/queue timing contracts.
    # The production default and Chinese follow-up pause are covered below.
    value.minimum_silence_ms=900;value.prepare()
    yield value,model
    value.close();assert not value.running


def frames(sequence=1):return [SimpleNamespace(sequence=sequence,pcm=b'\1\0'*480)]
def await_prediction(value):
    assert value.current is not None and value.current.done.wait(2)


def test_short_pause_never_submits_or_ends_even_with_complete_model(gate):
    value,model=gate
    assert not value.should_end(frames(),10,10.75)
    assert len(model.calls)==1 and value.current is None  # warmup only


def test_default_waits_for_one_second_followup_before_confident_completion():
    model=Model(.99);value=TurnEndGate(model_factory=lambda:model);value.prepare()
    try:
        assert not value.should_end(frames(),10,11.05)
        assert len(model.calls)==1 and value.current is None
        # A continuation arriving inside the grace period belongs to this turn.
        assert not value.should_end(frames(),11.1,12.15)
        assert not value.should_end(frames(),11.1,12.35);await_prediction(value)
        assert value.should_end(frames(),11.1,12.4)
        assert value.current is None
    finally:value.close()


def test_capture_preserves_speech_across_one_second_question_modifier_pause(monkeypatch):
    import audio.capture as capture_module
    from audio.ringbuffer import RingBuffer
    clock=[0.0];output=queue.Queue()
    class Complete:
        minimum_silence_ms=TurnEndGate.minimum_silence_ms
        def should_end(self,*args):return True
        def reset(self):pass
    monkeypatch.setattr(capture_module,'select_input_device',lambda *args:0)
    monkeypatch.setattr(capture_module,'time',SimpleNamespace(monotonic=lambda:clock[0],perf_counter=time.perf_counter))
    monkeypatch.setattr(capture_module,'_output_queue',lambda:output)
    capture=capture_module.Capture(RingBuffer(),turn_end_gate=Complete())
    values=iter([0]*20+[1000]*30+[0]*35+[1000]*35+[0]*60)
    class Feed:
        def get(self,**kwargs):
            try:value=next(values)
            except StopIteration:capture._running=False;raise queue.Empty
            clock[0]+=.03;return np.full(480,value,dtype='<i2')
    monkeypatch.setattr(capture_module,'RawAudioQueue',Feed());capture._running=True;capture._worker()
    segments=list(output.queue);assert len(segments)==1
    assert np.count_nonzero(np.frombuffer(segments[0].pcm,dtype='<i2'))==65*480


def test_complete_turn_ends_after_nonblocking_prediction(gate):
    value,model=gate;model.block=True;model.release.clear()
    started=time.perf_counter();assert not value.should_end(frames(),10,10.95)
    assert time.perf_counter()-started<.1
    model.release.set();await_prediction(value)
    assert value.should_end(frames(),10,11.04)
    assert value.diagnostics()['events'][-1]['reason']=='model_complete'


def test_incomplete_turn_holds_then_uses_bounded_silence(gate):
    value,model=gate;model.probability=.1
    assert not value.should_end(frames(),10,10.95);await_prediction(value)
    assert not value.should_end(frames(),10,11.8)
    assert value.should_end(frames(),10,13.01)
    assert len(model.calls)==2 and value.diagnostics()['events'][-1]['reason']=='maximum_silence'


def test_moderate_complete_result_leaves_grace_for_continuation(gate):
    value,model=gate;model.probability=.7
    assert not value.should_end(frames(),10,10.95);await_prediction(value)
    assert not value.should_end(frames(),10,11.35)
    assert value.should_end(frames(),10,11.55)


def test_resumed_speech_invalidates_old_complete_prediction(gate):
    value,model=gate
    assert not value.should_end(frames(),10,10.95);await_prediction(value)
    model.probability=.1
    assert not value.should_end(frames(),11.5,12.45);await_prediction(value)
    assert not value.should_end(frames(),11.5,12.55)
    assert value.discarded==1


def test_new_segment_and_reset_cannot_reuse_old_result(gate):
    value,_=gate
    value.should_end(frames(),10,10.95);await_prediction(value)
    value.reset();assert value.current is None
    assert not value.should_end(frames(99),10,10.95);await_prediction(value)
    assert value.current.key[0]==99


def test_worker_failure_refuses_endpoint_instead_of_silent_fallback(gate):
    value,model=gate;model.fail=True
    value.should_end(frames(),10,10.95);await_prediction(value)
    with pytest.raises(ValueError,match='voice_turn_gate_failed'):value.should_end(frames(),10,14)
    assert value.endings==0


def test_close_cancels_running_local_prediction_and_joins_worker(gate):
    value,model=gate;model.block=True;model.release.clear()
    value.should_end(frames(),10,10.95);value.close()
    assert not value.thread.is_alive()
    with pytest.raises(ValueError,match='voice_turn_gate_failed'):value.should_end(frames(),10,11)


def test_corrupt_model_is_never_replaced_or_loaded(tmp_path):
    file=tmp_path/'smart-turn-v3.2-cpu.onnx';file.write_bytes(b'corrupt original preserved')
    (tmp_path/'model.json').write_text(json.dumps(dict(revision=MODEL_REVISION,sha256=MODEL_SHA256)))
    with pytest.raises(ValueError,match='voice_turn_model_changed'):verify_model(tmp_path)
    assert file.read_bytes()==b'corrupt original preserved'


def test_missing_model_reports_explicit_setup_without_creating_files(tmp_path):
    with pytest.raises(ValueError,match='voice_turn_model_missing'):verify_model(tmp_path)
    assert list(tmp_path.iterdir())==[]


@pytest.mark.skipif(not (MODEL_DIRECTORY/'model.json').is_file(),reason='Optional local Smart Turn not installed')
def test_real_community_model_finite_cpu_prediction_without_network(monkeypatch):
    import socket
    monkeypatch.setattr(socket.socket,'connect',lambda *args:pytest.fail('network attempted'))
    model=SmartTurnModel()
    try:
        assert 0<=model.predict(np.full(32000,500,dtype='<i2').tobytes())['probability']<=1
        assert model.session.get_providers()==['CPUExecutionProvider']
    finally:model.cancel()


@pytest.mark.parametrize('enabled,expected',[(False,2),(True,1)])
def test_capture_short_pause_pcm_is_one_turn_only_with_opt_in_gate(monkeypatch,enabled,expected):
    import audio.capture as capture_module
    from audio.ringbuffer import RingBuffer
    clock=[0.0];output=queue.Queue()
    class Confirm:
        minimum_silence_ms=900
        def should_end(self,*args):return True
        def reset(self):pass
    monkeypatch.setattr(capture_module,'select_input_device',lambda *args:0)
    monkeypatch.setattr(capture_module,'time',SimpleNamespace(monotonic=lambda:clock[0],perf_counter=time.perf_counter))
    monkeypatch.setattr(capture_module,'_output_queue',lambda:output)
    capture=capture_module.Capture(RingBuffer(),turn_end_gate=Confirm() if enabled else None)
    values=iter([0]*20+[1000]*30+[0]*24+[1000]*35+[0]*40)
    class Feed:
        def get(self,**kwargs):
            try:value=next(values)
            except StopIteration:capture._running=False;raise queue.Empty
            clock[0]+=.03;return np.full(480,value,dtype='<i2')
    monkeypatch.setattr(capture_module,'RawAudioQueue',Feed());capture._running=True;capture._worker()
    segments=list(output.queue);assert len(segments)==expected
    if enabled:assert np.count_nonzero(np.frombuffer(segments[0].pcm,dtype='<i2'))==65*480


def test_capture_existing_duration_safety_cut_survives_incomplete_gate(monkeypatch):
    import audio.capture as capture_module
    from audio.ringbuffer import RingBuffer
    clock=[0.0];emitted=[]
    class Hold:
        minimum_silence_ms=900
        def should_end(self,*args):return False
        def reset(self):pass
    monkeypatch.setattr(capture_module,'select_input_device',lambda *args:0)
    monkeypatch.setattr(capture_module,'time',SimpleNamespace(monotonic=lambda:clock[0],perf_counter=time.perf_counter))
    output=SimpleNamespace(put_nowait=lambda seg:emitted.append((clock[0],seg)))
    monkeypatch.setattr(capture_module,'_output_queue',lambda:output)
    capture=capture_module.Capture(RingBuffer(),turn_end_gate=Hold());capture.MAX_SPEECH_MS=2000
    values=iter([1000]*30+[0]*60)
    class Feed:
        def get(self,**kwargs):
            try:value=next(values)
            except StopIteration:capture._running=False;raise queue.Empty
            clock[0]+=.03;return np.full(480,value,dtype='<i2')
    monkeypatch.setattr(capture_module,'RawAudioQueue',Feed());capture._running=True;capture._worker()
    assert len(emitted)==1 and emitted[0][0]<2.2


def test_full_prediction_queue_refuses_dispatch_at_silence_deadline(gate):
    value,model=gate;model.block=True;model.release.clear()
    value.should_end(frames(),10,10.95)
    deadline=time.monotonic()+1
    while len(model.calls)<2 and time.monotonic()<deadline:time.sleep(.005)
    assert len(model.calls)==2
    value.should_end(frames(),11,11.95)  # second request fills queue
    assert not value.should_end(frames(),12,12.95)
    with pytest.raises(ValueError,match='voice_turn_worker_unresponsive'):
        value.should_end(frames(),12,15.1)
    assert value.endings==0


def test_audio_cleanup_failure_still_closes_owned_endpoint_worker():
    from agent_service.voice_realtime import AudioRuntime
    closed=[];runtime=object.__new__(AudioRuntime)
    runtime.reference=SimpleNamespace(stats=lambda:{})
    def fail():raise RuntimeError('capture cleanup failed')
    runtime.capture=SimpleNamespace(stop=fail)
    runtime.turn_end_gate=SimpleNamespace(close=lambda:closed.append(True))
    with pytest.raises(RuntimeError,match='capture cleanup failed'):runtime.stop()
    assert closed==[True]
