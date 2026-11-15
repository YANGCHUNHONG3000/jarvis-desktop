"""Explicit speech-only choice and early interruption, without devices or API."""
import json
import queue
import threading
from types import SimpleNamespace

import numpy as np
import pytest

from agent_service.voice_interaction import read_interaction
from agent_service.voice_headphones import HeadphoneSpeechWorker, SpeechInterruptGate, speech_windows
from utils.payloads import AudioSegment, CancellationToken, RuntimeEvent


class Gate:
    available = True
    def __init__(self, values=None):
        self.values = values or [True]*100
        self.index = 0
    def reset(self):
        self.index = 0
    def process(self, frame):
        result = self.values[min(self.index, len(self.values)-1)]
        self.index += 1
        return result, .99 if result else .01


def pcm(windows=12, amplitude=500):
    return np.full(480*windows, amplitude, dtype='<i2').tobytes()


def test_default_still_requires_owner_and_headphones_need_explicit_selection(tmp_path):
    path = tmp_path/'mode.json'
    assert read_interaction(path)[0] == 'owner'
    config = {'schema': 1, 'mode': 'headphones', 'user_selected': True, 'headphones_confirmed': True}
    path.write_text(json.dumps(config), encoding='utf-8')
    mode, info = read_interaction(path)
    assert mode == 'headphones' and info['identity_verification'] is False
    assert len(info['config_sha256']) == 64


@pytest.mark.parametrize('field,value', [('schema', True), ('mode', 'unknown'),
    ('user_selected', False), ('headphones_confirmed', False), ('threshold', .1)])
def test_invalid_or_unconfirmed_mode_cannot_relax_owner(tmp_path, field, value):
    path = tmp_path/'mode.json'
    config = {'schema': 1, 'mode': 'headphones', 'user_selected': True, 'headphones_confirmed': True}
    config[field] = value
    path.write_text(json.dumps(config), encoding='utf-8')
    with pytest.raises(ValueError, match='voice_interaction_config_invalid'):
        read_interaction(path)


@pytest.mark.parametrize('audio,flags,accepted', [
    (pcm(), [True]*12, True), (pcm(), [False]*12, False),
    (pcm(amplitude=0), [True]*12, False), (pcm(windows=5), [True]*5, False),
    (pcm(), [True]*3+[False]+[True]*3+[False]*5, False)],
    ids=['speech', 'no-speech', 'silence', 'short', 'scattered'])
def test_speech_only_still_requires_consecutive_human_windows_and_energy(audio, flags, accepted):
    assert speech_windows(Gate(flags), audio)[0] is accepted


def test_speech_interrupts_before_an_entire_segment_or_asr_exists():
    events = []
    controller = SimpleNamespace(state=SimpleNamespace(value='speaking'), conversation_id='old')
    def interrupt():
        events.append('interrupt')
        controller.state.value = 'listening'
    controller.on_vad_trigger = interrupt
    capture = SimpleNamespace(speech_active=True)
    gate = SpeechInterruptGate(Gate(), capture, controller)
    frame = np.full(480, 500, dtype='<i2')
    for _ in range(5):
        gate.process(frame)
    assert events == []
    gate.process(frame)
    assert events == ['interrupt']
    assert gate.snapshot()[0]['identity_verified'] is False


def test_speech_does_not_interrupt_before_capture_has_the_prefix():
    controller = SimpleNamespace(state=SimpleNamespace(value='speaking'), conversation_id='old')
    events = []
    controller.on_vad_trigger = lambda: events.append(True)
    capture = SimpleNamespace(speech_active=False)
    gate = SpeechInterruptGate(Gate(), capture, controller)
    for _ in range(8):
        gate.process(np.full(480, 50, dtype='<i2'))
    assert events == []
    capture.speech_active = True
    gate.process(np.full(480, 50, dtype='<i2'))
    assert events == [True]


def test_worker_accepts_human_without_claiming_identity_and_preserves_barge_prefix():
    output = queue.Queue()
    controller = SimpleNamespace(state=SimpleNamespace(value='listening'), conversation_id='old')
    worker = HeadphoneSpeechWorker(cancel_token=CancellationToken(), controller=controller,
        interrupt_gate=SimpleNamespace(matched=lambda segment: True), gate=Gate(), output_queue=output)
    audio = pcm()
    segment = AudioSegment(audio, 16000, 1, 2, conversation_id='old')
    assert worker.accept(segment)
    result = output.get_nowait()
    assert result.pcm == audio and result.barge_candidate is True
    assert worker.last_result['identity_verified'] is False


def test_cancelled_worker_never_dispatches_fresh_audio():
    cancel, output = CancellationToken(), queue.Queue()
    cancel.cancel()
    worker = HeadphoneSpeechWorker(cancel_token=cancel,
        controller=SimpleNamespace(state=SimpleNamespace(value='speaking'), conversation_id='old',
            on_vad_trigger=lambda: pytest.fail('cancelled filter interrupted playback')),
        interrupt_gate=SimpleNamespace(matched=lambda segment: False), gate=Gate(), output_queue=output)
    assert not worker.accept(AudioSegment(pcm(), 16000, 1, 2))
    assert output.empty()


@pytest.mark.parametrize('amplitude', [50, 500])
@pytest.mark.parametrize('semantic_endpoint',[False,True])
def test_frozen_capture_preserves_prefix_and_interrupts_before_endpoint(monkeypatch, amplitude,semantic_endpoint):
    import audio.capture as capture_module
    from audio.ringbuffer import RingBuffer
    from controller import ConversationController
    from runtime.control_dispatcher import ControlDispatcher
    dispatcher = ControlDispatcher()
    controller = ConversationController(dispatcher=dispatcher)
    controller.start_conversation('old')
    controller.on_vad_timeout()
    controller.on_tts_started()
    monkeypatch.setattr(capture_module, 'select_input_device', lambda *args: 0)
    clock = [0.0]
    import time
    monkeypatch.setattr(capture_module, 'time', SimpleNamespace(monotonic=lambda: clock[0], perf_counter=time.perf_counter))
    output = queue.Queue()
    monkeypatch.setattr(capture_module, '_output_queue', lambda: output)
    gate=SimpleNamespace(minimum_silence_ms=900,should_end=lambda *args:True,reset=lambda:None) if semantic_endpoint else None
    capture = capture_module.Capture(RingBuffer(), controller=controller,turn_end_gate=gate)
    capture._barge_in_enabled = capture._barge_in_ready = capture._aec_open_mic = True
    capture.PRE_ROLL_MS = 360
    capture._barge_speech_gate = SpeechInterruptGate(Gate(), capture, controller)
    frames = iter([0]*20+[amplitude]*24+[0]*30)
    class Feed:
        def get(self, **kwargs):
            try:
                value = next(frames)
            except StopIteration:
                capture._running = False
                raise queue.Empty
            clock[0] += .03
            return np.full(480, value, dtype='<i2')
    monkeypatch.setattr(capture_module, 'RawAudioQueue', Feed())
    capture._running = True
    capture._worker()
    assert controller.state.value == 'listening'
    assert output.qsize() == 1
    captured = np.frombuffer(output.get_nowait().pcm, dtype='<i2')
    assert np.count_nonzero(captured) == 480*24


def test_changed_interaction_is_refused_before_opening_microphone(monkeypatch):
    from agent_service import voice_realtime as realtime
    runtime = object.__new__(realtime.AudioRuntime)
    runtime.device, runtime.mode, runtime.mode_info = {}, 'headphones', {'config_sha256': 'old'}
    opened = []
    runtime.player = SimpleNamespace(start=lambda: opened.append(True))
    monkeypatch.setattr(realtime, 'device_info', lambda: {})
    monkeypatch.setattr(realtime, 'read_interaction', lambda: ('owner', {'config_sha256': 'new'}))
    with pytest.raises(ValueError, match='voice_realtime_interaction_changed'):
        runtime.start('test')
    assert opened == []


def test_duplicate_mode_config_is_rejected(tmp_path):
    path = tmp_path/'mode.json'
    path.write_text('{"schema":1,"schema":1}', encoding='utf-8')
    with pytest.raises(ValueError):
        read_interaction(path)


def test_stale_segment_cannot_directly_interrupt_a_new_conversation():
    events, output = [], queue.Queue()
    controller = SimpleNamespace(state=SimpleNamespace(value='speaking'), conversation_id='new',
        on_vad_trigger=lambda: events.append(True))
    worker = HeadphoneSpeechWorker(cancel_token=CancellationToken(), controller=controller,
        interrupt_gate=SimpleNamespace(matched=lambda segment: False), gate=Gate(), output_queue=output)
    assert worker.accept(AudioSegment(pcm(), 16000, 1, 2, conversation_id='old'))
    assert events == []


def test_queue_failure_stops_admission_without_restart():
    output, source = queue.Queue(1), queue.Queue()
    output.put(object())
    source.put(AudioSegment(pcm(), 16000, 1, 2))
    worker = HeadphoneSpeechWorker(cancel_token=CancellationToken(),
        controller=SimpleNamespace(state=SimpleNamespace(value='listening')),
        interrupt_gate=SimpleNamespace(matched=lambda segment: False), gate=Gate(),
        input_queue=source, output_queue=output)
    worker.start()
    worker._thread.join(2)
    assert not worker.running and worker.error == 'Full'
    assert worker.total_segments == 1
