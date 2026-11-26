import json
from types import SimpleNamespace as N
import pytest

from agent_service.voice_streaming import SentenceReceiver,read_completion
from agent_service.voice_cloud import VoiceLedger,paid_voice_scope,voice_stream_parent,VoiceCloudError

META={'voice':{'style':'warm','speech_rate':0},'initiative':None,'web':{'query':None,'read_urls':[]}}


def receiver():
    calls=[];errors=[]
    def accept(meta):calls.append(('header',meta));return True
    return SentenceReceiver(accept,lambda text:calls.append(('text',text)),lambda:errors.append(True)),calls,errors


def test_incremental_unicode_escaped_quotes_and_metadata_before_first_speech():
    r,calls,errors=receiver();head=json.dumps({'meta':META},ensure_ascii=False)[:-1]
    r.feed(head+',"sentences":[')
    assert calls==[('header',META)]
    body='今天的“云”像龙。\n他笑着说："你好"。🐉'
    for ch in json.dumps(body,ensure_ascii=True):r.feed(ch)
    assert calls[-1]==('text',body) and not errors
    r.feed(',"还没有标点"]}');parsed=json.loads(r.content());r.finish()
    assert parsed['reply']==body+'还没有标点' and parsed['voice']==META['voice']


@pytest.mark.parametrize('wire',[
    '{"sentences":["不能播"],"meta":{}}',
    '{"meta":{"voice":1,"voice":2},"sentences":["不能播"]}',
    '{"meta":{},"sentences":[{"text":"不能播"}]}',
    '{"meta":{},"sentences":[],"meta":{}}',
    '{"meta":{},"sentences":["已部分说出"],"extra":0}',
    '{"meta":{},"sentences":["已部分说出"',
])
def test_invalid_or_truncated_stream_stops_output_and_never_claims_complete(wire):
    r,_,errors=receiver()
    for chunk in wire:r.feed(chunk)
    r.content()
    with pytest.raises(ValueError):r.finish()
    assert errors==[True]


def test_callback_failure_drains_the_rest_without_new_speech():
    seen=[];r=SentenceReceiver(lambda m:True,lambda t:(_ for _ in ()).throw(ValueError('local_tts_unknown')),
        lambda:seen.append('stopped'))
    r.feed(json.dumps(dict(meta=META,sentences=['第一句。','第二句。']),ensure_ascii=False))
    r.content()
    with pytest.raises(ValueError,match='local_tts_unknown'):r.finish()
    assert seen==['stopped'] and len(r.body)==2


class Response:
    status_code=200
    def __init__(self,lines):self.data=b''.join(lines);self.closed=False
    def iter_content(self,chunk_size):
        for i in range(0,len(self.data),7):yield self.data[i:i+7]
    def close(self):self.closed=True


def frame(content='',*,finish=None,usage=None,model='deepseek-flash'):
    return b'data: '+json.dumps(dict(id='same-id',model=model,choices=[dict(index=0,delta=dict(content=content),
        finish_reason=finish)],usage=usage),ensure_ascii=False).encode()+b'\n\n'


def test_sse_uses_final_usage_and_done_not_just_some_spoken_pcm():
    r,calls,_=receiver();wire=json.dumps(dict(meta=META,sentences=['先说这一句。','然后继续。']),ensure_ascii=False)
    rows=[frame(wire[:110]),frame(wire[110:]),frame(finish='stop',usage=dict(prompt_tokens=8,completion_tokens=12,total_tokens=20)),b'data: [DONE]\n\n']
    response=Response(rows);client=N(last_call={'model':'deepseek-flash'},clock=lambda:2,_check_deadline=lambda *a:None)
    data=read_completion(client,response,0,r);r.finish()
    assert data['usage']['total_tokens']==20 and json.loads(data['choices'][0]['message']['content'])['reply']=='先说这一句。然后继续。'
    assert [c[1] for c in calls if c[0]=='text']==['先说这一句。','然后继续。'] and response.closed


@pytest.mark.parametrize('problem',['no_done','no_usage','other_model','duplicate_usage','after_finish'])
def test_sse_missing_or_invalid_receipt_is_an_error_even_after_first_speech(problem):
    r,calls,errors=receiver();wire=json.dumps(dict(meta=META,sentences=['先说。']),ensure_ascii=False)
    usage=dict(prompt_tokens=1,completion_tokens=2,total_tokens=3)
    rows=[frame(wire),frame(finish='stop',usage=usage),b'data: [DONE]\n\n']
    if problem=='no_done':rows.pop()
    elif problem=='no_usage':rows[1]=frame(finish='stop')
    elif problem=='other_model':rows[1]=frame(finish='stop',usage=usage,model='wrong')
    elif problem=='duplicate_usage':rows.insert(2,frame(usage=usage))
    else:rows.insert(2,frame('extra'))
    client=N(last_call={'model':'deepseek-flash'},clock=lambda:2,_check_deadline=lambda *a:None)
    with pytest.raises(ValueError):read_completion(client,Response(rows),0,r)
    assert errors and ('text','先说。') in calls


def ledgers(tmp_path):
    return [VoiceLedger(kind,path=tmp_path/'ledger.sqlite3',limit_micro=5_000_000) for kind in ('llm','tts','asr')]


def test_only_current_locked_parent_can_lend_tts_admission_and_external_calls_still_block(tmp_path):
    llm,tts,asr=ledgers(tmp_path)
    with paid_voice_scope(llm):
        parent=llm.reserve(100,'a'*64)
        with pytest.raises(VoiceCloudError):
            with paid_voice_scope(tts):pass
        with voice_stream_parent(llm,parent):
            with pytest.raises(VoiceCloudError):
                with paid_voice_scope(asr):pass
            with paid_voice_scope(tts):
                child=tts.reserve(50,'b'*64);tts.settle(child,1,{})
        llm.settle(parent,1,{})
    with paid_voice_scope(tts):pass


def test_no_borrow_outside_scope_or_for_different_ledger(tmp_path):
    llm,tts,_=ledgers(tmp_path)
    with pytest.raises(ValueError):
        with voice_stream_parent(llm,'fake'):pass
    other=VoiceLedger('llm',path=tmp_path/'other.sqlite3')
    with paid_voice_scope(llm):
        parent=llm.reserve(100,'a'*64)
        with pytest.raises(ValueError):
            with voice_stream_parent(other,parent):pass
        llm.settle(parent,1,{})


def test_unknown_tts_stays_blocking_after_parent_settles_and_after_restart(tmp_path):
    llm,tts,_=ledgers(tmp_path)
    with paid_voice_scope(llm):
        parent=llm.reserve(100,'a'*64)
        with voice_stream_parent(llm,parent):
            with paid_voice_scope(tts):child=tts.reserve(50,'b'*64)
        with pytest.raises(ValueError,match='prior_effect_unknown'):
            with voice_stream_parent(llm,parent):pass
        llm.settle(parent,1,{})
    replacement=VoiceLedger('tts',path=tts.path)
    with pytest.raises(ValueError,match='prior_effect_unknown'):
        with paid_voice_scope(replacement):pass


def test_existing_unknown_is_never_admitted_as_a_stream_parent(tmp_path):
    llm,tts,_=ledgers(tmp_path);llm.reserve(100,'a'*64)
    with pytest.raises(ValueError,match='prior_effect_unknown'):
        with paid_voice_scope(llm):pass


def streaming_client(tmp_path,monkeypatch,meta=None,body=None,finish='stop'):
    from test_voice_model_length import model_client
    from test_voice_capabilities import caps
    client,http=model_client(tmp_path,monkeypatch)
    original=http.post
    def post(*a,**kw):
        original(*a,**kw)
        wire=json.dumps(dict(meta=meta or META,sentences=body or ['第一句话。','完整后半段。']),ensure_ascii=False)
        return Response([frame(wire[:105]),frame(wire[105:]),frame(finish=finish,
            usage=dict(prompt_tokens=10,completion_tokens=80,total_tokens=90)),b'data: [DONE]\n\n'])
    http.post=post
    return client,http,caps(tmp_path)


def test_real_client_stream_hook_preserves_original_settlement_and_one_model_call(tmp_path,monkeypatch):
    client,http,caps=streaming_client(tmp_path,monkeypatch);seen=[]
    def emit(control,policy,part):
        assert client.last_call['state']=='pending';seen.append(part)
    result=client.reply('陪聊',[],'你好',capabilities=caps,on_stream=emit)
    assert result=='第一句话。完整后半段。' and seen==[None,'第一句话。','完整后半段。']
    assert client.last_call['state']=='settled' and client.last_call['usage']['total_tokens']==90
    assert len(http.posts)==1 and http.posts[0]['stream'] and http.posts[0]['max_tokens']==393216
    sent=http.posts[0]['messages'][0]['content']
    assert '四个顶层字段' not in sent and '{"reply":"完整中文正文"' not in sent and 'meta在前' in sent


def test_invalid_voice_control_never_admits_early_speech_but_model_still_settles(tmp_path,monkeypatch):
    meta={**META,'voice':dict(style='warm',speech_rate=True)}
    client,_,caps=streaming_client(tmp_path,monkeypatch,meta=meta);seen=[]
    with pytest.raises(ValueError):client.reply('陪聊',[],'你好',capabilities=caps,on_stream=lambda *a:seen.append(a))
    assert not seen and client.last_call['state']=='settled'


@pytest.mark.parametrize('initiative',[False,True])
def test_stream_template_matches_actual_initiative_switch(initiative):
    from agent_service.voice_streaming import stream_system
    system=stream_system('人格和权限不变',initiative=initiative,workbuddy=True)
    example=next(line for line in system.splitlines() if line.startswith('{"meta":'))
    meta=json.loads(example)['meta']
    assert meta['workbuddy'] is None
    assert (meta['initiative'] is not None)==initiative
    if initiative:assert set(meta['initiative'])=={'facts','quiet','next_review_at','strategy'}


def test_search_plan_cannot_speak_a_speculative_sentence_before_search(tmp_path,monkeypatch):
    meta={**META,'web':dict(query='查询',read_urls=[])}
    client,_,caps=streaming_client(tmp_path,monkeypatch,meta=meta);seen=[]
    def stop(stage):raise ValueError('validation_stop_before_search')
    with pytest.raises(ValueError,match='validation_stop_before_search'):
        client.reply('陪聊',[],'查一下',capabilities=caps,on_stream=lambda *a:seen.append(a),admit_extra=stop)
    assert not seen and client.last_call['state']=='settled'


@pytest.mark.parametrize('mode',['complete','interrupt','rejected','truncated'])
def test_full_conversation_streams_before_model_settles_without_weakening_policy_or_invariants(tmp_path,monkeypatch,mode):
    from test_voice_realtime import expression_session,produce,playback_complete
    session,runtime,voice,events,_,_,_,_=expression_session()
    policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='等待')
    meta=dict(META)
    if mode=='rejected':
        from test_voice_initiative import service
        agent,_=service(tmp_path/'initiative');session.initiative=agent;meta['initiative']=None
    client,_,caps=streaming_client(tmp_path,monkeypatch,meta=meta,finish='length' if mode=='truncated' else 'stop')
    session.capabilities=caps;session.model_factory=lambda **kw:client
    if mode=='interrupt':voice.after_chunk=lambda:session.interrupt('test_barge_in')
    original=voice.synthesize;seen=[]
    def synthesize(text,**kw):
        seen.append(client.last_call['state']);yield from original(text,**kw)
    voice.synthesize=synthesize
    job=produce(session)
    assert client.last_call['state']=='settled'
    if mode=='complete':
        playback_complete(session,runtime,job)
        assert job.row['state']=='completed' and job.row['tts_text_complete'] and seen[0]=='pending'
    else:
        session.finish(job)
        assert job.row['state']!='completed'
        if mode=='rejected':assert not seen;agent.close()
        if mode=='interrupt':assert job.row['interrupted']
    assert all(v['status']=='PASS' for v in session.snapshot()['invariants'].values())
