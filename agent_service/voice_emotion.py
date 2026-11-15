"""Whitelist-only interpretation of optional Doubao ASR emotion metadata."""
from dataclasses import dataclass,field
import math
import uuid

LABELS=frozenset({'angry','happy','neutral','sad','surprise'})


@dataclass(frozen=True)
class AsrEmotionTicket:
    pcm_sha256:str
    audio_seconds:float
    identifier:str=field(default_factory=lambda:uuid.uuid4().hex)


def asr_request(emotion=False):
    value={'user':{'uid':'jarvis-voice'},
        'audio':{'format':'pcm','rate':16000,'bits':16,'channel':1,'language':'zh-CN'},
        'request':{'model_name':'bigmodel','enable_itn':True,'enable_punc':True}}
    if emotion:value['request'].update(show_utterances=True,enable_emotion_detection=True)
    return value


def _number(value,*,maximum=None):
    if type(value) not in (str,int,float):return None
    try:number=float(value)
    except (ValueError,OverflowError):return None
    if not math.isfinite(number) or number<0 or maximum is not None and number>maximum:return None
    return number


def parse_emotion(result,*,request_id,pcm_sha256,audio_seconds):
    evidence=dict(source='doubao-asr-emotion',status='missing',emotion_hint='unknown',
        request_id=request_id,input_sha256=pcm_sha256,total_audio_seconds=audio_seconds,
        ser_confidence=None,confidence_kind='uncalibrated_provider_scores',segments=[],tags=[])
    utterances=result.get('utterances')
    if utterances is None or utterances==[]:return evidence
    if type(utterances) is not list:
        evidence['status']='invalid';return evidence
    labels=[]
    for utterance in utterances:
        if type(utterance) is not dict:
            evidence['segments'].append(dict(emotion='unknown',model_score=None,start_ms=None,end_ms=None));continue
        additions=utterance.get('additions')
        additions=additions if type(additions) is dict else {}
        label=additions.get('emotion')
        label=label if type(label) is str and label in LABELS else 'unknown'
        start=_number(utterance.get('start_time'),maximum=audio_seconds*1000+1000)
        end=_number(utterance.get('end_time'),maximum=audio_seconds*1000+1000)
        if start is None or end is None or end<start:start=end=None
        evidence['segments'].append(dict(emotion=label,model_score=_number(additions.get('emotion_score'),maximum=1),
            start_ms=start,end_ms=end))
        if label!='unknown':labels.append(label)
    evidence['tags']=list(dict.fromkeys(labels))
    if not labels:return evidence
    if len(labels)!=len(utterances):evidence['status']='partial'
    elif len(set(labels))>1:evidence['status']='mixed'
    else:evidence.update(status='observed',emotion_hint=labels[0])
    return evidence


def context_from_asr(ticket,call):
    base=dict(source='doubao-asr-emotion',status='source_mismatch',emotion_hint='unknown',
        ticket_id=ticket.identifier,input_sha256=ticket.pcm_sha256,total_audio_seconds=ticket.audio_seconds,
        ser_confidence=None,confidence_kind='uncalibrated_provider_scores',segments=[],tags=[])
    if (type(call) is not dict or call.get('state')!='settled' or call.get('emotion_requested') is not True
            or call.get('request_id')!=ticket.identifier or call.get('input_sha256')!=ticket.pcm_sha256):return base
    value=call.get('emotion')
    if (type(value) is not dict or value.get('request_id')!=ticket.identifier
            or value.get('input_sha256')!=ticket.pcm_sha256):return base
    # Revalidate the canonical shape instead of forwarding arbitrary provider text.
    segments=value.get('segments')
    if type(segments) is not list:
        base['status']='invalid';return base
    result={'utterances':[dict(start_time=s.get('start_ms'),end_time=s.get('end_ms'),
        additions=dict(emotion=s.get('emotion'),emotion_score=s.get('model_score')))
        if type(s) is dict else None for s in segments]}
    evidence=parse_emotion(result,request_id=ticket.identifier,pcm_sha256=ticket.pcm_sha256,audio_seconds=ticket.audio_seconds)
    if not result['utterances'] and value.get('status')=='invalid':evidence['status']='invalid'
    return dict(evidence,ticket_id=ticket.identifier)
