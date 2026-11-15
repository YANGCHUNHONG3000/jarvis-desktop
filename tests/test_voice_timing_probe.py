import queue
import time
from types import SimpleNamespace

import numpy as np
import pytest

from agent_service.voice_realtime import guarded_player_type
from utils.payloads import RuntimeEvent
from validation.voice_timing_probe import VoiceTimingProbe,apply_timing_events,dac_delay,endpoint_timing


def test_endpoint_last_vad_frame_is_separate_from_submitted_segment_end():
    event={'kind':'end','key':(1,100.),'silence_ms':1200.,'reason':'model_complete'}
    observed=endpoint_timing(101.2,[event])
    assert observed['last_vad_speech_frame_monotonic']==100. and observed['endpoint_silence_seconds']==1.2
    assert not endpoint_timing(104.,[event])['endpoint_observed']
    assert not endpoint_timing(101.2,[event,event])['endpoint_observed']
    assert not endpoint_timing(1.,[{'kind':'end','key':(1,float('nan')),'silence_ms':1200}])['endpoint_observed']


@pytest.mark.parametrize('info,expected',[
    ({'outputBufferDacTime':10.03,'currentTime':10.},.03),
    (SimpleNamespace(outputBufferDacTime=10.,currentTime=10.),0.),
    ({'outputBufferDacTime':9.,'currentTime':10.},None),({},None)])
def test_missing_or_invalid_device_clock_is_not_reported_as_zero_latency(info,expected):
    result=dac_delay(info)
    assert result is None if expected is None else result==pytest.approx(expected)


def test_metrics_keep_cloud_pcm_device_signal_and_interrupt_flush_distinct():
    row=dict(id='one',segment_end_monotonic=101.2,first_pcm_monotonic=104.,interrupt_monotonic=106.,
             timing={'last_vad_speech_frame_monotonic':100.})
    events=queue.SimpleQueue()
    for event in [dict(kind='first_device_buffer',estimated_dac_monotonic=105.),
                  dict(kind='first_device_nonzero',estimated_dac_monotonic=105.06),
                  dict(kind='flush',monotonic=106.05,estimated_dac_quiet_monotonic=106.08)]:
        events.put(dict(conversation_id='one',**event))
    apply_timing_events([row],events);timing=row['timing']
    assert timing['segment_end_to_source_pcm_seconds']==2.8
    assert timing['last_vad_frame_to_source_pcm_seconds']==4.
    assert timing['last_vad_frame_to_estimated_dac_signal_seconds']==5.06
    assert timing['device_leading_silence_seconds']==.06
    assert timing['control_to_flush_seconds']==.05 and timing['control_to_estimated_dac_quiet_seconds']==.08


def player_and_probe():
    player=guarded_player_type()(dispatcher=SimpleNamespace(broadcast=lambda *a:None))
    player._active_conversation_id='one';player._cache=bytearray(np.array([0,0,0,100,200],dtype='<i2').tobytes())
    probe=VoiceTimingProbe(SimpleNamespace(player=player),muted_output=True)
    return player,probe


def test_tap_keeps_original_callback_pcm_and_measures_nonzero_sample_offset():
    player,probe=player_and_probe();output=np.zeros((16,1),dtype=np.int16)
    player._audio_callback(output,16,{'outputBufferDacTime':10.02,'currentTime':10.},None)
    assert output[:,0].tolist()==[0,0,0,100,200]+[0]*11
    assert player._bytes_rendered==10
    first=probe.events.get_nowait();signal=probe.events.get_nowait()
    assert first['kind']=='first_device_buffer' and signal['kind']=='first_device_nonzero'
    assert signal['offset_samples']==3 and signal['before_hardware_mute']
    # Subtracting large monotonic timestamps loses sub-nanosecond precision.
    assert signal['estimated_dac_monotonic']-first['estimated_dac_monotonic']==pytest.approx(3/player._sample_rate,abs=1e-8)


def test_tap_preserves_nonblocking_cache_lock_and_reports_no_nonexistent_pcm():
    player,probe=player_and_probe();output=np.ones((16,1),dtype=np.int16)
    player._cache_lock.acquire()
    try:player._audio_callback(output,16,{},None)
    finally:player._cache_lock.release()
    assert not output.any() and player._bytes_rendered==0 and probe.events.empty()


def test_flush_observation_does_not_erase_already_queued_dac_tail_estimate():
    player,probe=player_and_probe();output=np.zeros((16,1),dtype=np.int16)
    player._audio_callback(output,16,{'outputBufferDacTime':10.02,'currentTime':10.},None)
    tail=player._render_until
    probe.events.get_nowait();probe.events.get_nowait()
    player.on_control_event(RuntimeEvent.FLUSH_PCM,{'conversation_id':'one'})
    event=probe.events.get_nowait()
    assert event['kind']=='flush' and event['conversation_id']=='one'
    assert event['estimated_dac_quiet_monotonic']>=tail
    assert not player._cache and player._render_until==0.


@pytest.mark.parametrize('fails',[False,True])
def test_low_latency_is_scoped_to_open_and_restored_even_when_stream_fails(monkeypatch,fails):
    import sounddevice as sd
    from audio.player import PCMPlayer
    original=list(sd.default.latency);seen=[]
    def start(player):
        seen.append(list(sd.default.latency))
        if fails:raise RuntimeError('fixture-open-failed')
    monkeypatch.setattr(PCMPlayer,'start',start)
    player=guarded_player_type()(dispatcher=SimpleNamespace(broadcast=lambda *a:None))
    if fails:
        with pytest.raises(RuntimeError,match='fixture-open-failed'):player.start()
    else:player.start()
    assert seen==[[original[0],'low']] and list(sd.default.latency)==original
