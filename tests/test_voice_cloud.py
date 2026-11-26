"""Direct transport and shared-ledger boundaries; zero network/hardware."""
import base64
import gzip
import json
import ssl

import pytest
import requests

from agent_service import voice_cloud as vc
from agent_service.budget import BudgetLedger


POLICY = {'schema':1,'authorized':True,'llm':'deepseek-flash','asr_resource':vc.ASR_RESOURCE,
          'tts_resource':'seed-tts-2.0','speaker':vc.SPEAKER,'network':'direct'}
MARKDOWN = '|豆包语音合成模型2.0 |推理服务\\-API调用 |3元/万字符 |\n' \
           '|大模型流式语音识别 |推理服务\\-API调用 |4.5元/小时 |'


class Prices:
    def check(self):return {'accounting':'conservative_ceiling_not_invoice'}


class Response:
    def __init__(self, *, lines=(), content=b'', status=200):
        self.lines,self.content,self.status_code=lines,content,status
        self.headers={}
        self.closed=False
    def __enter__(self):return self
    def __exit__(self,*args):self.close()
    def close(self):self.closed=True
    def iter_lines(self,**kwargs):yield from self.lines
    def iter_content(self,*args,**kwargs):
        yield b'\n'.join(self.lines)+b'\n' if self.lines else self.content


def sse(code=0, data=None, units=None):
    value={'code':code,'data':base64.b64encode(data).decode() if data is not None else None}
    if units is not None:value['usage']={'text_words':units}
    return b'data: '+json.dumps(value).encode()


class Session:
    def __init__(self,response=None):
        self.response=response or Response(lines=[sse(data=b'\x01\0'*240),sse(20000000,units=2)])
        self.posts=[];self.gets=[];self.trust_env=True;self.proxies={'https':'bad-proxy'}
        self.cookies=requests.cookies.RequestsCookieJar()
    def post(self,url,**kwargs):self.posts.append((url,kwargs));return self.response
    def get(self,url,**kwargs):
        self.gets.append((url,kwargs))
        return Response(content=MARKDOWN.encode())
    def close(self):pass


class WS:
    def __init__(self, frames):self.frames=iter(frames);self.sent=[]
    async def send(self,data):self.sent.append(data)
    async def recv(self):return next(self.frames)
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass


def asr_frame(text='你好', *, final=True, code=0):
    from asr.volc_core import _hdr,_frame
    return _frame(_hdr(9,2 if final else 0,1,1),gzip.compress(
        json.dumps({'code':code,'result':{'text':text}}).encode()))


@pytest.fixture
def setup(tmp_path,monkeypatch):
    policy=tmp_path/'voice.json';policy.write_text(json.dumps(POLICY),encoding='utf-8')
    monkeypatch.setattr(vc,'_key',lambda path:'not-a-real-key-for-offline-tests')
    db=tmp_path/'ledger.sqlite3'
    def make(*,frames=None,session=None,stop=lambda:False):
        calls=[]
        ws=WS(frames if frames is not None else [asr_frame()])
        def connect(url,**kwargs):calls.append((url,kwargs));return ws
        voice=vc.DoubaoVoice(voice_permission=policy,ledger_path=db,session=session or Session(),
                            connect=connect,prices=Prices(),stop=stop)
        return voice,calls,ws
    return make,db,policy


def test_direct_sessions_ignore_environment_proxy(monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY','http://127.0.0.1:9')
    monkeypatch.setenv('ALL_PROXY','socks5://127.0.0.1:9')
    session=vc.direct_session()
    assert session.trust_env is False and session.proxies=={}
    assert session.get_adapter('https://example.com').max_retries.total==0
    session.close()


def test_protocol_dependency_failure_is_before_reservation_or_connection(setup,monkeypatch):
    import builtins,sqlite3
    voice,_,_=setup[0]()
    original=builtins.__import__
    def missing(name,*a,**kw):
        if name=='asr.volc_core':raise ModuleNotFoundError('test local protocol missing')
        return original(name,*a,**kw)
    monkeypatch.setattr(builtins,'__import__',missing)
    with pytest.raises(ModuleNotFoundError):voice.transcribe(b'\1\0'*16000)
    with sqlite3.connect(setup[1]) as db:assert db.execute('select count(*) from reservations').fetchone()[0]==0
    assert voice.last_asr is None


def test_asr_tls_direct_final_and_conservative_billing(setup):
    make,db,_=setup;voice,calls,ws=make()
    assert voice.transcribe(b'\x01\0'*16000)=='你好'
    assert len(calls)==1
    options=calls[0][1]
    assert options['proxy'] is None and options['ssl'].check_hostname
    assert options['ssl'].verify_mode==ssl.CERT_REQUIRED
    assert voice.last_asr['state']=='settled'
    assert voice.last_asr['charged_micro']==vc.ASR_MICRO_PER_SECOND
    assert len(ws.sent)==6
    assert voice.asr_ledger.snapshot()['held_micro']==0


def emotion_frame(utterances):
    from asr.volc_core import _hdr,_frame
    return _frame(_hdr(9,2,1,1),gzip.compress(json.dumps(
        {'result':{'text':'我其实挺开心。','utterances':utterances}}).encode()))


@pytest.mark.parametrize('utterances',[None,[],[None],{'malformed':True},
    [{'start_time':0,'end_time':800,'additions':{'emotion':'surprise','emotion_score':'0.91'}}],
    [{'additions':{'emotion':'happy'}},{'additions':{'emotion':'sad'}}]])
def test_opt_in_emotion_shares_asr_receipt_and_binds_actual_body(setup,utterances):
    from hashlib import sha256
    make,db,_=setup;voice,calls,ws=make(frames=[emotion_frame(utterances)])
    pcm=b'\x01\0'*16000;identifier='a'*32
    assert voice.transcribe(pcm,emotion=True,request_id=identifier)=='我其实挺开心。'
    encoded=gzip.decompress(ws.sent[0][8:]);request=json.loads(encoded)
    assert request['request']['show_utterances'] is True and request['request']['enable_emotion_detection'] is True
    assert calls[0][1]['additional_headers']['X-Api-Request-Id']==identifier
    assert len(calls)==1 and voice.last_asr['state']=='settled'
    assert voice.last_asr['request_sha256']==sha256(encoded).hexdigest()
    assert voice.last_asr['input_sha256']==sha256(pcm).hexdigest()
    assert voice.last_asr['emotion']['request_id']==identifier
    with voice.asr_ledger._transaction(write=False) as database:
        row=database.execute('SELECT request_hash,charge_micro FROM reservations').fetchone()
    assert row[0]==vc.PREFIX+'asr:'+sha256(vc.ASR_RESOURCE.encode()+pcm+encoded).hexdigest()
    assert row[1]==vc.ASR_MICRO_PER_SECOND


def test_legacy_asr_body_and_hash_unchanged_without_emotion_opt_in(setup):
    from hashlib import sha256
    make,_,_=setup;voice,_,ws=make();pcm=b'\x01\0'*16000;voice.transcribe(pcm)
    encoded=gzip.decompress(ws.sent[0][8:]);request=json.loads(encoded)
    assert request=={'user':{'uid':'jarvis-voice'},
        'audio':{'format':'pcm','rate':16000,'bits':16,'channel':1,'language':'zh-CN'},
        'request':{'model_name':'bigmodel','enable_itn':True,'enable_punc':True}}
    assert encoded==json.dumps(request).encode('utf-8')
    assert 'emotion' not in voice.last_asr and voice.last_asr['emotion_requested'] is False
    with voice.asr_ledger._transaction(write=False) as database:
        assert database.execute('SELECT request_hash FROM reservations').fetchone()[0]==vc.PREFIX+'asr:'+sha256(vc.ASR_RESOURCE.encode()+pcm).hexdigest()


@pytest.mark.parametrize('options',[{'emotion':1},{'emotion':'true'},{'request_id':'bad'},{'request_id':True}])
def test_invalid_emotion_options_are_rejected_before_reserving(setup,options):
    make,_,_=setup;voice,calls,_=make()
    with pytest.raises(vc.VoiceCloudError):voice.transcribe(b'\x01\0'*16000,**options)
    assert calls==[] and voice.asr_ledger.snapshot()['held_micro']==0


@pytest.mark.parametrize('pcm',[b'',b'x',b'x'*(vc.MAX_PCM+2),'text',None],
                         ids=['empty','odd','too-large','text','none'])
def test_invalid_audio_never_dispatches_or_reserves(setup,pcm):
    make,_,_=setup;voice,calls,_=make()
    with pytest.raises(vc.VoiceCloudError):voice.transcribe(pcm)
    assert calls==[] and voice.asr_ledger.snapshot()['held_micro']==0


@pytest.mark.parametrize('frames',[[asr_frame(final=False)], [asr_frame(code=45000001)], [b'bad']])
def test_incomplete_or_error_asr_keeps_hold_and_no_retry(setup,frames):
    make,db,_=setup;voice,calls,_=make(frames=frames)
    with pytest.raises(vc.VoiceCloudError,match='voice_asr_unknown'):voice.transcribe(b'\x01\0'*16000)
    assert len(calls)==1 and voice.last_asr['state']=='unknown'
    new_voice,new_calls,_=make()
    with pytest.raises(vc.VoiceCloudError,match='voice_prior_effect_unknown'):
        new_voice.transcribe(b'\x01\0'*16000)
    assert new_calls==[] and voice.asr_ledger.snapshot()['held_micro']==vc.ASR_MICRO_PER_SECOND


def test_tts_streams_before_final_and_settles_only_after_final(setup):
    make,_,_=setup;session=Session();voice,_,_=make(session=session)
    stream=voice.synthesize('你好')
    assert next(stream)==b'\x01\0'*240
    assert voice.last_tts['state']=='pending' and voice.tts_ledger.snapshot()['held_micro']>0
    assert list(stream)==[]
    assert voice.last_tts['state']=='settled' and voice.last_tts['charged_micro']==2*vc.TTS_MICRO_PER_CHAR
    assert session.posts[0][1]['proxies']=={} and session.posts[0][1]['verify'] is True
    assert session.posts[0][1]['allow_redirects'] is False
    assert session.trust_env is False and session.proxies=={}


def test_article_voice_and_resume_require_settled_matching_audio(setup, tmp_path, monkeypatch):
    import hashlib
    import wave
    from decimal import Decimal
    from tools import article_reading as reading

    make, _, permission = setup
    session = Session()
    monkeypatch.setattr(reading, 'DoubaoVoice', lambda: make(session=session)[0])
    blocks = ['春天来了。', '出门散步。']
    plan = {'overall_style': '轻松自然。', 'sections': [
        {'start': i, 'end': i, 'speech_rate': -7, 'style': 'storytelling', 'direction': '放松地读。'}
        for i in (1, 2)]}
    male = vc.ARTICLE_SPEAKERS[1]
    folder = tmp_path / 'article'
    limit = Decimal('1')
    original_segment = reading._segment

    def interrupt_before_second(voice, output, index, text, control, speaker):
        if index == 2:
            raise InterruptedError()
        return original_segment(voice, output, index, text, control, speaker)

    monkeypatch.setattr(reading, '_segment', interrupt_before_second)
    with pytest.raises(InterruptedError):
        reading.render(blocks, plan, folder, limit, speaker=male)
    assert len(session.posts) == 1
    # Simulate a crash between a settled ledger/write of the PCM and publication of its final receipt.
    (folder / 'tts-01.json').unlink()
    monkeypatch.setattr(reading, '_segment', original_segment)
    result = reading.render(blocks, plan, folder, limit, speaker=male)
    assert len(session.posts) == 2
    for _, kwargs in session.posts:
        assert json.loads(kwargs['data'])['req_params']['speaker'] == male
        assert kwargs['headers']['X-Api-Resource-Id'] == 'seed-tts-2.0'
    receipt = reading.read_json(folder / 'tts-01.json')
    assert receipt['state'] == 'settled' and receipt['recovered_from_ledger'] is True
    assert receipt['pcm_sha256'] == hashlib.sha256((folder / 'segment-01.pcm').read_bytes()).hexdigest()
    with wave.open(str(result), 'rb') as wav:
        assert wav.getframerate() == 24000 and wav.getnframes() == 480
    assert reading.render(blocks, plan, folder, limit, speaker=male) == result
    with pytest.raises(ValueError, match='different'):
        reading.render(blocks, plan, folder, limit)
    assert json.loads(permission.read_text()) == POLICY
    (folder / 'segment-02.pcm').write_bytes(b'\0\0')
    with pytest.raises(ValueError, match='PCM'):
        reading.render(blocks, plan, folder, limit, speaker=male)
    assert len(session.posts) == 2


def test_article_render_rejects_unknown_without_second_post(setup, tmp_path, monkeypatch):
    from decimal import Decimal
    from tools import article_reading as reading

    session = Session(Response(lines=[sse(data=b'\x01\0' * 240)]))
    monkeypatch.setattr(reading, 'DoubaoVoice', lambda: setup[0](session=session)[0])
    plan = {'overall_style': '自然。', 'sections': [
        {'start': 1, 'end': 1, 'speech_rate': -5, 'style': 'storytelling', 'direction': '自然地读。'}]}
    args = (['你好。'], plan, tmp_path / 'article', Decimal('1'))
    with pytest.raises(ValueError, match='Unsupported'):
        reading.render(*args, speaker='unapproved')
    with pytest.raises(vc.VoiceCloudError, match='unknown'):
        reading.render(*args)
    with pytest.raises(ValueError, match='settled'):
        reading.render(*args)
    assert len(session.posts) == 1


@pytest.mark.parametrize('lines',[
    [sse(data=b'\x01\0'*240)],
    [sse(20000000,units=2)],
    [sse(data=b'\x01\0'*240),sse(20000000)],
    [sse(data=b'\x01\0'*240),sse(55000000,units=2)],
    [sse(data=b'x'),sse(20000000,units=2)],
    [b'data: {bad'],
    [sse(data=b'\x01\0'*240),sse(20000000,units=10000)],
])
def test_tts_missing_proof_or_pcm_retains_unknown_without_retry(setup,lines):
    make,_,_=setup;session=Session(Response(lines=lines));voice,_,_=make(session=session)
    with pytest.raises(vc.VoiceCloudError,match='voice_tts_unknown'):list(voice.synthesize('你好'))
    assert len(session.posts)==1 and voice.tts_ledger.snapshot()['held_micro']>0
    assert voice.last_tts['state']=='unknown'
    with pytest.raises(vc.VoiceCloudError,match='voice_prior_effect_unknown'):
        list(voice.synthesize('另一个请求'))
    assert len(session.posts)==1


def test_closing_stream_preserves_unknown_hold(setup):
    make,_,_=setup;voice,_,_=make()
    stream=voice.synthesize('你好');next(stream);stream.close()
    assert voice.last_tts['state']=='unknown' and voice.tts_ledger.snapshot()['held_micro']>0


def test_sse_accepts_split_bytes_and_crlf_without_waiting_for_full_reply():
    class SplitResponse:
        def iter_content(self,**kwargs):
            for chunk in [b'da',b'ta: {}\r',b'\n',b':keepalive\n',b'data: {"end":true}']:
                yield chunk
    import time
    assert list(vc.sse_lines(SplitResponse(),lambda:False,time.monotonic()))==[
        b'data: {}',b':keepalive',b'data: {"end":true}']


def test_sse_stops_oversized_unterminated_line_before_json_parse():
    class LargeResponse:
        def iter_content(self,**kwargs):
            for _ in range(257):yield b'x'*8192
    import time
    with pytest.raises(vc.VoiceCloudError,match='voice_tts_frame_too_large'):
        list(vc.sse_lines(LargeResponse(),lambda:False,time.monotonic()))


def test_old_unknown_hold_is_preserved_and_not_released(setup):
    make,db,_=setup;old=BudgetLedger(path=db);rid=old.reserve(1234,'historical-unknown')
    voice,_,_=make();voice.transcribe(b'\x01\0'*16000)
    assert old.snapshot()['held_micro']==1234
    with old._transaction(write=False) as database:
        assert database.execute('SELECT charge_micro FROM reservations WHERE id=?',(rid,)).fetchone()==(None,)


def test_cross_instance_lock_refuses_parallel_dispatch(setup):
    _,db,_=setup;one=vc.VoiceLedger('asr',path=db);two=vc.VoiceLedger('tts',path=db)
    with vc.paid_voice_scope(one):
        with pytest.raises(vc.VoiceCloudError,match='voice_call_in_progress'):
            with vc.paid_voice_scope(two):pytest.fail('lock bypassed')


@pytest.mark.parametrize('change',[{'network':'proxy'},{'authorized':False},{'schema':True},
    {'llm':'other'},{'asr_resource':'volc.seedasr.sauc.concurrent'},{'speaker':'other'}])
def test_voice_authorization_is_exact_and_does_not_grant_other_routes(setup,change):
    make,_,policy=setup;policy.write_text(json.dumps({**POLICY,**change}),encoding='utf-8')
    voice,calls,_=make()
    with pytest.raises(vc.VoiceCloudError,match='voice_permission_invalid'):voice.transcribe(b'\1\0'*16000)
    assert calls==[] and voice.asr_ledger.snapshot()['held_micro']==0


def test_duplicate_authorization_fields_are_rejected(tmp_path):
    p=tmp_path/'voice.json';p.write_text('{"authorized":true,"authorized":false}',encoding='utf-8')
    with pytest.raises(vc.VoiceCloudError):vc.read_permission(p)


def test_asr_two_resource_is_explicit_bound_in_ws_and_ledger(setup):
    make,_,policy=setup
    policy.write_text(json.dumps({**POLICY,'asr_resource':'volc.seedasr.sauc.duration'}))
    voice,calls,_=make()
    assert voice.transcribe(b'\1\0'*16000)
    assert voice.last_asr['resource']=='volc.seedasr.sauc.duration'
    assert calls[0][1]['additional_headers']['X-Api-Resource-Id']=='volc.seedasr.sauc.duration'


def test_asr_two_requires_its_own_verified_price():
    text=MARKDOWN+'\n|豆包流式语音识别模型2.0 |推理服务\\-API调用 |1元/小时 |'
    assert '豆包流式语音识别模型2.0' in vc.checked_voice_prices(text,'volc.seedasr.sauc.duration')['published_rates']
    with pytest.raises(vc.VoiceCloudError):
        vc.checked_voice_prices(MARKDOWN,'volc.seedasr.sauc.duration')


def test_cancel_before_dispatch_has_no_reservation(setup):
    make,_,_=setup;voice,calls,_=make(stop=lambda:True)
    with pytest.raises(vc.VoiceCloudError,match='voice_cancelled'):voice.transcribe(b'\x01\0'*16000)
    assert calls==[] and voice.asr_ledger.snapshot()['held_micro']==0


def test_voice_price_parser_accepts_current_published_rates():
    assert vc.checked_voice_prices(MARKDOWN)['accounting']=='conservative_ceiling_not_invoice'


@pytest.mark.parametrize('text',[MARKDOWN.replace('3元/万字符','11元/万字符'),
    MARKDOWN.replace('4.5元/小时','8元/小时'),MARKDOWN.splitlines()[0],MARKDOWN+'\n'+MARKDOWN])
def test_unknown_or_increased_prices_stop_dispatch(text):
    with pytest.raises(vc.VoiceCloudError):vc.checked_voice_prices(text)


def test_voice_price_cache_is_bounded_and_reuses_read_only_proof():
    session=Session();now=[0.0];prices=vc.VoicePrices(session,clock=lambda:now[0])
    assert prices.check()==prices.check() and len(session.gets)==1
    now[0]=301;prices.check();assert len(session.gets)==2
    assert all(c[1]['proxies']=={} and c[1]['verify'] and not c[1]['allow_redirects'] for c in session.gets)


def test_deepseek_voice_reuses_shared_client_with_separate_permission(setup,tmp_path,monkeypatch):
    _,db,policy=setup
    global_permission=tmp_path/'global.json'
    global_permission.write_text(json.dumps({'authorized':True,'provider':'openai','model':'keep-desktop',
        'timezone':'America/New_York','budget_mode':'unlimited','daily_limit_cny':None,'rolling_limit_cny':None}),encoding='utf-8')
    key=tmp_path/'key.txt';key.write_text('not-a-real-key-for-offline-tests',encoding='utf-8')
    client=vc.VoiceDeepSeekClient(voice_permission=policy,ledger=vc.VoiceLedger('llm',path=db),
        session=Session(),permission_path=global_permission)
    client.key_path=key
    seen=[]
    def complete(self,system,user,max_tokens):
        seen.append((self._permission(),system,json.loads(user),max_tokens))
        return '我在听。'
    monkeypatch.setattr(vc.CloudClient,'complete',complete)
    monkeypatch.setattr('agent_service.model._public_search_proxy',lambda:pytest.fail('proxy helper called'))
    before=global_permission.read_bytes()
    assert client.reply('温和陪聊',[], '你好')=='我在听。'
    assert seen[0][0]['provider']=='deepseek' and seen[0][-1] is None
    assert global_permission.read_bytes()==before and client.session.trust_env is False
    assert client.session.proxies=={}


def test_pending_status_is_read_only_and_only_reports_voice_prefix(setup):
    _,db,_=setup;old=BudgetLedger(path=db);old.reserve(123,'historical')
    voice=vc.VoiceLedger('llm',path=db);rid=voice.reserve(456,'request')
    assert vc.pending_voice_reservations(db)==[rid]
    assert old.snapshot()['held_micro']==579


@pytest.mark.parametrize('expression',[False,True])
@pytest.mark.parametrize('memory_context',[None,{'retrieved':[{'user':'我喜欢乌龙茶。','assistant':'记住了。',
    'recorded_at':'2026-11-13T00:00:00+00:00','source':'voice'}]}])
def test_inherited_deepseek_http_success_keeps_native_ledger_and_direct_route(setup,tmp_path,monkeypatch,memory_context,expression):
    _,db,policy=setup
    global_permission=tmp_path/'global.json'
    global_permission.write_text(json.dumps({'authorized':True,'provider':'openai','model':'unchanged',
        'timezone':'America/New_York','budget_mode':'unlimited','daily_limit_cny':None,'rolling_limit_cny':None}),encoding='utf-8')
    key=tmp_path/'key.txt';key.write_text('not-a-real-offline-key',encoding='utf-8')
    html='<table><tr><th>模型</th><th>deepseek-flash</th><th>deepseek-v4-pro</th></tr>'
    for label,rates in [('百万tokens输入 缓存命中',[.02,.04]),('百万tokens输入 缓存未命中',[1,2]),('百万tokens输出',[4,8])]:
        for period,price in zip(['空闲时段','高峰时段'],rates):
            html+=f'<tr><td>{label}</td><td>{period}</td><td>{price}元</td><td>9元</td></tr>'
    html+='</table>'
    result={'model':'deepseek-flash','usage':{'prompt_tokens':12,'completion_tokens':4,'total_tokens':16},
        'choices':[{'message':{'content':'我在听。'},'finish_reason':'stop'}]}
    if expression:result['choices'][0]['message']['content']='[voice:{"style":"soothing","speech_rate":-8}]\n我在听。'
    class CompleteSession(Session):
        def get(self,url,**kwargs):
            self.gets.append((url,kwargs))
            if url.endswith('/models'):
                return Response(content=json.dumps({'data':[{'id':'deepseek-flash','context_window':1048576,'max_output_tokens':8192}]}).encode())
            return Response(content=html.encode())
    session=CompleteSession(Response(content=json.dumps(result).encode()))
    client=vc.VoiceDeepSeekClient(voice_permission=policy,ledger=vc.VoiceLedger('llm',path=db),
        session=session,permission_path=global_permission)
    client.key_path=key
    monkeypatch.setattr('agent_service.model._public_search_proxy',lambda:pytest.fail('proxy helper used'))
    from agent_service.voice_expression import load_persona
    cue={'emotion_hint':'sad','ser_confidence':None} if expression else None
    assert client.reply('自然陪聊',[],'你好',memory_context=memory_context,acoustic_context=cue,
        voice_persona=load_persona()[0] if expression else None)=='我在听。'
    assert len(session.posts)==1 and client.last_call['state']=='settled'
    body=json.loads(session.posts[0][1]['data'])
    assert body['model']=='deepseek-flash' and body['thinking']=={'type':'disabled'}
    content=json.loads(body['messages'][1]['content'])
    assert content['history']==[] and content['user']=='你好'
    if memory_context is None:assert 'memory_context' not in content
    else:assert content['memory_context']==memory_context
    if expression:
        assert content['acoustic_context']==cue and client.last_voice_control=={'style':'soothing','speech_rate':-8,'status':'valid'}
    else:assert 'acoustic_context' not in content
    assert all(options['proxies']=={} and not options['allow_redirects'] for _,options in session.gets+session.posts)
    with client.ledger._transaction(write=False) as database:
        hashes=[r[0] for r in database.execute('SELECT request_hash FROM reservations')]
    assert len(hashes)==1 and hashes[0].startswith(vc.PREFIX+'llm:')
    assert client.ledger.snapshot()['charged_micro']==12*2+4*8


@pytest.mark.parametrize('rate',[-50,-12,0,20,100])
def test_doubao_controls_are_real_parameters_and_not_spoken_text(setup,rate):
    from hashlib import sha256
    make,db,_=setup;session=Session();voice,_,_=make(session=session)
    control={'speech_rate':rate,'context_text':'请用自然温暖的语气说话。'}
    assert b''.join(voice.synthesize('我在听。',voice_control=control))
    encoded=session.posts[0][1]['data'];body=json.loads(encoded);params=body['req_params']
    assert params['text']=='我在听。' and params['speaker']==vc.SPEAKER
    assert params['audio_params']['speech_rate']==rate and 'emotion' not in params['audio_params']
    assert type(params['additions']) is str and json.loads(params['additions'])=={'context_texts':[control['context_text']]}
    assert voice.last_tts['voice_control']==control and voice.last_tts['state']=='settled'
    with voice.tts_ledger._transaction(write=False) as database:
        assert database.execute('SELECT request_hash FROM reservations').fetchone()[0]==vc.PREFIX+'tts:'+sha256(encoded).hexdigest()


@pytest.mark.parametrize('control',[{'speech_rate':True,'context_text':'温暖'},
    {'speech_rate':101,'context_text':'温暖'},{'speech_rate':0,'context_text':''},
    {'speech_rate':0,'context_text':'温暖','speaker':'other'}])
def test_invalid_speech_controls_stop_before_any_paid_request(setup,control):
    make,_,_=setup;session=Session();voice,_,_=make(session=session)
    with pytest.raises(ValueError,match='voice_tts_control_invalid'):list(voice.synthesize('测试',voice_control=control))
    assert session.posts==[] and voice.tts_ledger.snapshot()['held_micro']==0
