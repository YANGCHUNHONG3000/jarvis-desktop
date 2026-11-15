import json,threading
from pathlib import Path
from types import SimpleNamespace
import pytest
from agent_service.voice_expression import load_persona,parse_voice_reply,VoiceExpression
from agent_service.voice_affect import Ticket


@pytest.fixture
def persona():return load_persona()[0]


@pytest.mark.parametrize('rate',[-50,-8,0,25,100])
def test_valid_control_is_separate_from_unbounded_plain_body(persona,rate):
    body='这是完整故事。'*2000
    result,control=parse_voice_reply('[voice:'+json.dumps(dict(style='soothing',speech_rate=rate))+']\n'+body,persona)
    assert result==body and control==dict(style='soothing',speech_rate=rate,status='valid')


@pytest.mark.parametrize('value',[{'style':'missing','speech_rate':0},{'style':'warm','speech_rate':True},
    {'style':'warm','speech_rate':101},{'style':'warm','speech_rate':-51},{'style':'warm','speech_rate':'fast'},
    {'style':'warm','speech_rate':0,'provider':'other'},None,[]])
def test_bad_control_defaults_without_speaking_metadata_or_losing_body(persona,value):
    body='我在听，你慢慢说。';result,control=parse_voice_reply('[voice:'+json.dumps(value)+']\n'+body,persona)
    assert result==body and control['status']=='invalid_defaulted' and control['speech_rate']==0


def test_plain_reply_and_inline_body_remain_complete(persona):
    assert parse_voice_reply('没有控制行的完整正文。',persona)[0]=='没有控制行的完整正文。'
    text='[voice:{"style":"warm","speech_rate":-3}]第一句。\n第二句。'
    assert parse_voice_reply(text,persona)[0]=='第一句。\n第二句。'
    assert parse_voice_reply('[voice:{broken\n完整正文。',persona)[0]=='完整正文。'
    with pytest.raises(ValueError,match='voice_reply_body_missing'):parse_voice_reply('[voice:{bad}]',persona)


def test_persona_is_editable_but_malformed_config_is_not_silently_accepted(tmp_path,persona):
    persona['description']='自定义风格';path=tmp_path/'persona.json';path.write_text(json.dumps(persona),encoding='utf-8')
    assert load_persona(path)[1]['description']=='自定义风格'
    persona['default_speech_rate']=101;path.write_text(json.dumps(persona),encoding='utf-8')
    with pytest.raises(ValueError,match='voice_persona_invalid'):load_persona(path)


class Acoustic:
    def prepare(self):pass
    def submit(self,pcm):return Ticket()
    def result(self,ticket,timeout):
        return dict(status='observed',emotion_hint='neutral',ser_confidence=None,total_audio_seconds=16,
            observed_audio_seconds=8,prosody=dict(active_seconds=7))
    def diagnostics(self):return {'ready':True}
    def close(self):pass


def test_audio_window_is_not_confused_with_full_transcript_rate():
    expression=VoiceExpression(acoustic_factory=Acoustic)
    context=expression.context(Ticket(),'这是十六秒的完整文字。')
    assert 'recognized_characters_per_active_second' not in context and context['ser_confidence'] is None
    assert '个人基线' in expression.persona['fusion_prompt'] or '个体' in expression.persona['fusion_prompt']


def test_late_audio_cue_does_not_wait_for_worker_or_borrow_prior_turn():
    from agent_service.voice_affect import VoiceAffect
    parent=object.__new__(VoiceAffect);ticket=Ticket();ticket2=Ticket()
    result=parent.result(ticket,timeout=0)
    assert result['status']=='late_ignored' and result['ticket_id']==ticket.identifier
    ticket.value={'emotion_hint':'happy'};ticket.done.set()
    assert parent.result(ticket2,timeout=0)['emotion_hint']=='unknown'


def test_failed_acoustic_preparation_remains_explicit_and_closes_worker():
    closed=[]
    class Broken(Acoustic):
        def prepare(self):raise ValueError('fixture failed')
        def close(self):closed.append(True)
    expression=VoiceExpression(acoustic_factory=Broken);expression.prepare()
    assert expression.error and closed==[True]
