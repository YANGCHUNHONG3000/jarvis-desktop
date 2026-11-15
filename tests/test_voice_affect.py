"""Installed offline community acoustic component; no hardware or cloud API."""
from pathlib import Path
import numpy as np
import pytest
from agent_service.voice_affect import VoiceAffect,ROOT

pytestmark=pytest.mark.skipif(not (ROOT/'data/voice_affect_runtime/model.json').is_file(),reason='Optional cached SenseVoice not registered')


def test_real_local_model_reports_uncalibrated_cues_and_closes_cleanly():
    import soundfile as sf
    worker=VoiceAffect()
    try:
        worker.prepare();silence=worker.submit(b'\0\0'*16000)
        assert silence.done.wait(10)
        assert worker.result(silence,0)['status']=='insufficient_audio'
        source=ROOT/'validation/artifacts/voice-clone-replay-20261113/owner-reference.wav'
        if source.exists():audio,rate=sf.read(source,dtype='int16');assert rate==16000;pcm=audio.tobytes()
        else:pcm=(np.sin(2*np.pi*150*np.arange(32000)/16000)*1000).astype('<i2').tobytes()
        ticket=worker.submit(pcm);assert ticket.done.wait(10)
        result=worker.result(ticket,0)
        assert result['status']=='observed' and result['ser_confidence'] is None
        assert result['emotion_hint'] in {'neutral','happy','sad','angry','unknown'}
        assert result['observed_audio_seconds']<=8 and result['prosody']['pitch_observed_seconds']<=3
        assert worker.diagnostics()['cloud_calls']==0 and worker.error is None
        assert result['ticket_id']==ticket.identifier and result['ticket_id']!=silence.identifier
    finally:worker.close()
    assert worker.process.poll()==0 and not worker.thread.is_alive()
