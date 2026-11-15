"""Conversation continuity and no-replay behavior, without devices or network."""
import pytest
from agent_service.voice_companion import VoiceConversation


def make_session(*,failure=None):
    events=[];stopped=[False]
    class Voice:
        last_asr=last_tts=None
        def transcribe(self,pcm):
            events.append('asr');self.last_asr={'state':'settled'}
            if failure=='asr':raise ValueError('voice_asr_unknown')
            return '今天有点累'
        def synthesize(self,text):
            events.append('tts');self.last_tts={'state':'pending'}
            if failure=='tts':raise ValueError('voice_tts_unknown')
            yield b'\1\0'*240
            self.last_tts={'state':'settled'}
    class Model:
        last_call=None
        def reply(self,system,history,text):
            events.append(('model',list(history),text))
            self.last_call={'state':'pending' if failure=='model' else 'settled'}
            if failure=='model':raise ValueError('model_http_402')
            return '我陪你聊聊。'
    def record():
        events.append('record')
        if failure=='cancel':stopped[0]=True
        return b'\1\0'*16000
    def play(chunks):
        events.append('play')
        assert b''.join(chunks)
        return {'played':True,'first_write_seconds':.1}
    session=VoiceConversation(voice=Voice(),model=Model(),record=record,play=play,stop=lambda:stopped[0])
    return session,events


def test_three_turns_preserve_context_and_require_human_audio_confirmation():
    session,events=make_session()
    for _ in range(3):
        row=session.turn()
        assert row['state']=='completed' and row['played'] and not row['human_heard']
        assert row['asr_call']['state']==row['model_call']['state']==row['tts_call']['state']=='settled'
    models=[x for x in events if isinstance(x,tuple)]
    assert len(models[0][1])==0 and len(models[1][1])==2 and len(models[2][1])==4
    before=list(events)
    with pytest.raises(ValueError):session.turn()
    assert events==before


@pytest.mark.parametrize('failure',['asr','model','tts','cancel'])
def test_failure_stops_remaining_stages_and_blocks_replay(failure):
    session,events=make_session(failure=failure)
    row=session.turn()
    assert row['state']=='failed' and session.halted
    assert not row['played']
    before=list(events)
    with pytest.raises(ValueError):session.turn()
    assert events==before
    if failure in {'asr','cancel'}:assert not any(isinstance(x,tuple) for x in events)
    if failure in {'asr','model','cancel'}:assert 'tts' not in events
