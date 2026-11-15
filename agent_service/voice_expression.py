"""Editable companion persona and separated, validated TTS expression controls."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PERSONA=ROOT/'personas/jarvis_companion.json'
from .voice_paths import data_path
OVERRIDE=data_path('voice_persona.json')
CONTROL_GUIDE=('在回复第一行输出且仅输出一次[voice:{"style":"warm","speech_rate":0}]，换行后写要说的正文。'
    'style必须从提供的styles选择，speech_rate必须是[-50,100]的整数，0为正常、负数慢、正数快；'
    '按情境自然调整，遵从用户明确的语速要求。控制行只供语音系统使用，不是朗读内容。'
    '正文保持自然完整，不输出其他控制标签，不因为此格式省略正文，不限制篇幅。')


def load_persona(path=None):
    path=Path(path) if path is not None else (OVERRIDE if OVERRIDE.exists() else PERSONA)
    raw=path.read_bytes();value=json.loads(raw)
    if (value.get('schema')!=1 or not all(isinstance(value.get(k),str) and value[k].strip()
            for k in ('id','character_name','description','persona_prompt','fusion_prompt'))
            or not isinstance(value.get('styles'),dict) or not value['styles']
            or not all(isinstance(k,str) and k.isidentifier() and isinstance(v,str) and v.strip()
                for k,v in value['styles'].items())
            or value.get('default_style') not in value['styles']
            or type(value.get('default_speech_rate')) is not int
            or not -50<=value['default_speech_rate']<=100):raise ValueError('voice_persona_invalid')
    return value,dict(id=value['id'],description=value['description'],path=str(path),sha256=sha256(raw).hexdigest())


def parse_voice_reply(raw,persona):
    """Only the reserved first control line is removed; body length is untouched."""
    body=raw.strip();style=persona['default_style'];rate=persona['default_speech_rate'];status='missing_defaulted'
    if body.startswith('[voice:'):
        first,separator,rest=body.partition('\n')
        body=rest.strip()
        try:
            value,consumed=json.JSONDecoder().raw_decode(first[len('[voice:'):])
            end=len('[voice:')+consumed
            if end>1024 or first[end:end+1]!=']':raise ValueError('invalid header ending')
            body=(first[end+1:]+'\n'+rest).strip()
            if (set(value)!={'style','speech_rate'} or value['style'] not in persona['styles']
                    or type(value['speech_rate']) is not int or not -50<=value['speech_rate']<=100):
                raise ValueError('invalid control')
            style,rate=value['style'],value['speech_rate'];status='valid'
        except (ValueError,TypeError,KeyError):status='invalid_defaulted'
    if not body:raise ValueError('voice_reply_body_missing')
    return body,dict(style=style,speech_rate=rate,status=status)


class VoiceExpression:
    def __init__(self,*,persona_path=None,acoustic_factory=None):
        self.persona,self.info=load_persona(persona_path)
        self.asr_emotion=acoustic_factory is None
        self.acoustic=acoustic_factory() if acoustic_factory is not None else None
        self.error=None;self.previous_voice=None

    def prepare(self):
        if self.acoustic is None:return
        try:self.acoustic.prepare()
        except Exception as error:
            self.error=type(error).__name__+':'+str(error);self.acoustic.close()

    def begin(self,pcm):
        if self.acoustic is not None:return self.acoustic.submit(pcm)
        from .voice_emotion import AsrEmotionTicket
        return AsrEmotionTicket(sha256(pcm).hexdigest(),len(pcm)/32000)

    def context(self,ticket,text,*,asr_call=None):
        if self.acoustic is not None:evidence=self.acoustic.result(ticket,timeout=.15)
        else:
            from .voice_emotion import context_from_asr
            evidence=context_from_asr(ticket,asr_call)
        context=deepcopy(evidence)
        active=context.get('prosody',{}).get('active_seconds')
        if (isinstance(active,(int,float)) and active>0
                and context.get('observed_audio_seconds')==context.get('total_audio_seconds')):
            context['recognized_characters_per_active_second']=round(sum(c.isalnum() for c in text)/active,2)
        context['interpretation']='Auxiliary audio cues only; no calibrated emotion probability or individual pitch baseline.'
        if self.previous_voice is not None:context['previous_reply_voice']=deepcopy(self.previous_voice)
        return context

    def remember_control(self,control,completed):
        self.previous_voice=dict(style=control['style'],speech_rate=control['speech_rate'],fully_played=completed)

    def system(self):
        return ('\n'+self.persona['persona_prompt']+'\n'+self.persona['fusion_prompt']+'\n'+CONTROL_GUIDE+
            '\n可选styles：'+','.join(self.persona['styles']))

    def tts_control(self,control):
        return dict(speech_rate=control['speech_rate'],context_text=self.persona['styles'][control['style']])

    def diagnostics(self):return dict(persona=self.info,acoustic=(self.acoustic.diagnostics() if self.acoustic is not None else
        dict(provider='doubao-asr-emotion',configured=True,running=False,network='direct',extra_cloud_calls=0)),preparation_error=self.error)
    def close(self):
        if self.acoustic is not None:self.acoustic.close()
