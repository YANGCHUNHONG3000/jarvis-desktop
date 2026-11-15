"""Recorded frame adapter scope and pacing; no physical audio or provider calls."""
from types import SimpleNamespace
import threading

import numpy as np
import pytest
import soundfile as sf

from validation import voice_recording_replay as replay


def test_file_input_is_resampled_and_uses_actual_capture_callback_shape(tmp_path,monkeypatch):
    source=tmp_path/'pcm24.wav'
    sf.write(source,np.ones(4800,dtype=np.float32)*.1,48000,subtype='PCM_24')
    original=source.read_bytes();frames=[];clock=[0.0]
    monkeypatch.setattr(replay,'time',SimpleNamespace(monotonic=lambda:clock[0],
        sleep=lambda seconds:clock.__setitem__(0,clock[0]+seconds)))
    runtime=replay.RecordingAudioRuntime.__new__(replay.RecordingAudioRuntime)
    runtime.health=lambda:None
    runtime.capture=SimpleNamespace(_audio_callback=lambda data,*args:frames.append(data.copy()))
    runtime.feed(source,leading=0,trailing=0)
    assert len(frames)==4 and all(frame.shape==(480,1) and frame.dtype==np.int16 for frame in frames)
    assert abs(clock[0]-.12)<1e-6 and source.read_bytes()==original


def test_multispeaker_channel_files_are_not_silently_mixed(tmp_path):
    source=tmp_path/'stereo.wav';sf.write(source,np.zeros((1600,2)),16000)
    runtime=replay.RecordingAudioRuntime.__new__(replay.RecordingAudioRuntime)
    with pytest.raises(ValueError,match='must_be_mono'):runtime.feed(source)


def test_file_clock_keeps_silent_frames_advancing_after_injected_file(monkeypatch):
    import queue
    runtime=replay.RecordingAudioRuntime.__new__(replay.RecordingAudioRuntime)
    runtime._file_input_stop=threading.Event();runtime._file_frames=queue.Queue();runtime._file_input_error=None
    done=threading.Event();runtime._file_frames.put((np.ones(480,dtype='<i2'),done))
    frames=[];clock=[0.0]
    runtime.capture=SimpleNamespace(_audio_callback=lambda data,*args:frames.append(data.copy()))
    def advance(seconds):
        clock[0]+=seconds
        if len(frames)==3:runtime._file_input_stop.set()
    monkeypatch.setattr(replay,'time',SimpleNamespace(monotonic=lambda:clock[0],sleep=advance))
    runtime._file_clock()
    assert done.is_set() and len(frames)==3 and np.any(frames[0])
    assert not np.any(frames[1]) and not np.any(frames[2]) and runtime._file_input_error is None


@pytest.mark.parametrize('change',['device','mode'])
def test_start_refuses_changed_device_or_interaction_before_speaker(change,monkeypatch):
    runtime=replay.RecordingAudioRuntime.__new__(replay.RecordingAudioRuntime)
    runtime.device={'id':1};runtime.mode_info={'mode':'headphones'}
    monkeypatch.setattr(replay,'device_info',lambda:{'id':2 if change=='device' else 1})
    monkeypatch.setattr(replay,'read_interaction',lambda:('headphones',{'mode':'owner' if change=='mode' else 'headphones'}))
    with pytest.raises(ValueError,match='configuration_changed'):runtime.start('test')
