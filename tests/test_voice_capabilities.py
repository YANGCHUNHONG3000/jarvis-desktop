"""Capability boundaries, accounting and real conversation admission; no network/devices."""
from io import BytesIO
import json
from types import SimpleNamespace

from PIL import Image
import pytest

from agent_service.voice_capabilities import (CapabilitySettings, CompanionCapabilities,
    DeepSeekVision, ManualQuestion, normalize_image, image_receipts, parse_capability_reply)
from agent_service.voice_search import DeepSeekSearch, checked_search_price
from agent_service.voice_cloud import pending_voice_reservations, VoiceLedger
from test_voice_model_length import model_client, Response


def png():
    out=BytesIO();Image.new('RGB',(360,180),'green').save(out,format='PNG');return out.getvalue()


def envelope(reply='你好。',query=None,initiative=None):
    return json.dumps(dict(reply=reply,voice=dict(style='warm',speech_rate=0),initiative=initiative,
        web=dict(query=query)),ensure_ascii=False)


def caps(tmp_path, **kw):
    settings=CapabilitySettings(tmp_path/'capabilities.json')
    settings.save(search=True,vision=True,fetch=False)  # Legacy summary-only path remains selectable.
    return CompanionCapabilities(settings, **kw)


def test_capability_switches_persist_and_unknown_provider_fails(tmp_path):
    settings=CapabilitySettings(tmp_path/'settings.json')
    settings.save(search=False,vision=True)
    selected=CompanionCapabilities(settings).selected()
    assert selected['search'] is None and isinstance(selected['vision'],DeepSeekVision)
    assert CapabilitySettings(settings.path).read()['search'] is None
    with pytest.raises(ValueError,match='unavailable'):
        CompanionCapabilities(settings,vision_providers={}).selected()
    settings.path.write_text('{"schema":1,"search":"arbitrary","vision":null}')
    with pytest.raises(ValueError,match='provider_unavailable'):CompanionCapabilities(settings).selected()
    settings.path.write_text('{"schema":1,"search":"https://unapproved","vision":null}')
    with pytest.raises(ValueError,match='settings_invalid'):settings.read()


def test_image_normalization_strips_metadata_resizes_and_rejects_nonimage():
    out=BytesIO();im=Image.new('RGB',(4000,2000),'blue');im.save(out,format='JPEG',comment=b'private')
    raw=normalize_image(out.getvalue())
    with Image.open(BytesIO(raw)) as normalized:
        assert normalized.size==(2048,1024) and normalized.info=={}
    assert 'private' not in json.dumps(image_receipts((raw,)))
    with pytest.raises(ValueError,match='input_invalid'):normalize_image(b'%PDF document')
    animated=BytesIO();Image.new('RGB',(10,10),'red').save(animated,format='GIF',save_all=True,
        append_images=[Image.new('RGB',(10,10),'blue')],duration=100)
    with pytest.raises(ValueError):normalize_image(animated.getvalue())
    with pytest.raises(ValueError):ManualQuestion(' ')


@pytest.mark.parametrize('query', ['', 'x'*129, False, '查询'])
def test_search_plan_invalid_or_disabled_never_dispatches(query):
    with pytest.raises(ValueError,match='search_plan_invalid'):
        parse_capability_reply(envelope(query=query),None,initiative=False,search_allowed=False)


def test_no_search_normal_turn_has_one_json_call(tmp_path,monkeypatch):
    client,http=model_client(tmp_path,monkeypatch,reply=envelope('给你讲个故事。'))
    assert client.reply('陪聊',[],'讲故事',capabilities=caps(tmp_path))=='给你讲个故事。'
    assert len(http.posts)==1 and len(client.last_calls)==1 and client.last_sources==[]
    assert http.posts[0]['response_format']=={'type':'json_object'}


def test_null_web_is_a_safe_no_operation_alias():
    value=json.loads(envelope('已按资料回答。'));value['web']=None
    reply,_,_,query=parse_capability_reply(json.dumps(value),None,initiative=False,search_allowed=False)
    assert reply=='已按资料回答。' and query is None


def test_image_call_is_opt_in_and_base64_excluded_from_recomputed_bound(tmp_path,monkeypatch):
    client,http=model_client(tmp_path,monkeypatch,reply=envelope('绿色长方形。'))
    raw=png()
    assert client.reply('看图',[],'画面是什么',images_png=(raw,),capabilities=caps(tmp_path))=='绿色长方形。'
    sent=http.posts[0]['messages'][1]['content']
    assert sent[1]['image_url']['url'].startswith('data:image/png;base64,')
    from agent_service.model_images import IMAGE_TOKEN_BOUND
    assert IMAGE_TOKEN_BOUND<=client.last_call['prompt_token_bound']<IMAGE_TOKEN_BOUND+10000
    assert not client._allow_provider_images() and client.last_call['state']=='settled'
    settings=CapabilitySettings(tmp_path/'disabled.json');settings.save(search=True,vision=False)
    with pytest.raises(ValueError,match='vision_disabled'):
        client.reply('看图',[],'画面是什么',images_png=(raw,),capabilities=CompanionCapabilities(settings))
    assert len(http.posts)==1


class SearchStub:
    last_call=None
    def search(self,client,query):
        self.last_call=dict(state='settled',reservation_id='search-stub')
        return dict(sources=[dict(id=1,url='https://example.com',title='资料',summary='数据',snippet='摘要')])


@pytest.mark.parametrize('interrupt_stage',[None,'searching','thinking_after_search'])
def test_multistage_only_admits_after_previous_receipt(tmp_path,monkeypatch,interrupt_stage):
    client,http=model_client(tmp_path,monkeypatch,reply=envelope('',query='北京 当前天气'))
    original=http.post
    def post(*a,**kw):
        response=original(*a,**kw)
        if len(http.posts)==2:response.body=json.dumps(dict(model='deepseek-flash',usage=dict(
            prompt_tokens=20,completion_tokens=80,total_tokens=100),choices=[dict(finish_reason='stop',
            message=dict(content=envelope('查到了资料[1]。')))])).encode()
        return response
    http.post=post
    stages=[]
    def admit(stage):
        stages.append(stage)
        assert client.last_calls[-1]['state']=='settled'
        if stage==interrupt_stage:raise ValueError('test_interrupted')
    if interrupt_stage:
        with pytest.raises(ValueError,match='test_interrupted'):
            client.reply('陪聊',[],'查天气',capabilities=caps(tmp_path,search_providers={'deepseek':SearchStub}),admit_extra=admit)
        assert len(http.posts)==1
        assert len(client.last_calls)==(1 if interrupt_stage=='searching' else 2)
    else:
        assert client.reply('陪聊',[],'查天气',capabilities=caps(tmp_path,search_providers={'deepseek':SearchStub}),admit_extra=admit)=='查到了资料[1]。'
        assert len(http.posts)==2 and len(client.last_calls)==3 and len(client.last_sources)==1
    assert not client._initiative_json


def test_ordinary_initiative_policy_is_preserved(tmp_path,monkeypatch):
    policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='等待')
    client,http=model_client(tmp_path,monkeypatch,reply=envelope('北京时间已提供。',initiative=policy))
    assert client.reply('陪聊',[],'几点',initiative_context={'enabled':True},capabilities=caps(tmp_path))=='北京时间已提供。'
    assert client.last_initiative==policy and client.last_initiative_status=='parsed_json'


def test_search_final_does_not_replan_user_strategy_from_web_evidence(tmp_path,monkeypatch):
    policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='等用户提问')
    client,http=model_client(tmp_path,monkeypatch,reply=envelope('',query='官方文档',initiative=policy))
    original=http.post
    def post(*a,**kw):
        response=original(*a,**kw)
        if len(http.posts)==2:
            response.body=json.dumps(dict(model='deepseek-flash',usage=dict(prompt_tokens=20,
                completion_tokens=30,total_tokens=50),choices=[dict(finish_reason='stop',message=dict(
                content=envelope('已找到官方资料[1]。')))])).encode()
        return response
    http.post=post
    assert client.reply('陪聊',[],'查资料',initiative_context={'enabled':True},
        capabilities=caps(tmp_path,search_providers={'deepseek':SearchStub}))=='已找到官方资料[1]。'
    assert client.last_initiative==policy
    first=json.loads(http.posts[0]['messages'][1]['content'])
    final=json.loads(http.posts[1]['messages'][1]['content'])
    assert 'initiative_context' in first and 'initiative_context' not in final
    assert '"initiative":null' not in http.posts[0]['messages'][0]['content']
    assert len(client.last_calls)==3


def test_missing_policy_holds_proactivity_without_losing_user_answer(tmp_path,monkeypatch):
    from agent_service.voice_initiative import VoiceInitiative,InitiativeStore
    store=InitiativeStore(tmp_path/'initiative.db');store.enable(True)
    initiative=VoiceInitiative(store=store)
    revision,_=initiative.observe_user('请回答问题。','current-user')
    client,_=model_client(tmp_path,monkeypatch,reply=envelope('正常回答问题。'))
    assert client.reply('陪聊',[],'请回答问题。',initiative_context=initiative.context(),capabilities=caps(tmp_path))=='正常回答问题。'
    assert client.last_initiative is None and client.last_initiative_status=='missing'
    assert initiative.apply_feedback(None,'请回答问题。','current-user',revision) is False
    state=store.read();assert state['review_hold'] and state['next_review_at'] is None
    assert state['error']=='voice_initiative_feedback_invalid' and state['quiet_until'] is None
    initiative.close()


@pytest.mark.parametrize('mode',['ok','empty','bad_source','bad_json','network'])
def test_search_fee_unknown_and_no_automatic_retry(tmp_path,monkeypatch,mode):
    client,http=model_client(tmp_path,monkeypatch)
    import requests
    rows=[] if mode=='empty' else [dict(title='原文',url='https://example.com',summary='摘要',snippet='简介')]
    if mode=='bad_source':rows[0]['url']='file:///C:/private'
    posts=[]
    http.get=lambda *a,**kw:Response('Search 每 1,000 次成功请求 5元 results 不计费'.encode())
    def post(*a,**kw):
        posts.append(kw)
        if mode=='network':raise requests.Timeout()
        return Response(b'not-json' if mode=='bad_json' else json.dumps(dict(results=rows)).encode())
    http.post=post;provider=DeepSeekSearch()
    if mode in ('bad_source','bad_json','network'):
        with pytest.raises(ValueError):provider.search(client,'中文搜索')
    else:assert len(provider.search(client,'中文搜索')['sources'])==len(rows)
    assert len(posts)==1
    if mode in ('bad_json','network'):
        assert provider.last_call['state']=='pending' and len(pending_voice_reservations(client.ledger.path))==1
        with pytest.raises(ValueError,match='prior_effect_unknown'):provider.search(client,'另一个问题')
        assert len(posts)==1
    else:
        assert provider.last_call['state']=='settled'
        assert provider.last_call['charged_micro']==(0 if mode=='empty' else 5000)


def test_price_changes_reject_before_paid_request():
    with pytest.raises(ValueError,match='price_changed'):
        checked_search_price('Search 每 1,000 次成功请求 6元 results 不计费')


def test_citations_can_only_reference_returned_sources():
    from agent_service.voice_capabilities import validate_citations
    validate_citations('资料[1]，另一处[2]。',[{'id':1},{'id':2}])
    with pytest.raises(ValueError,match='citation_invalid'):
        validate_citations('编造来源[3]。',[{'id':1},{'id':2}])


def test_manual_question_uses_original_lifecycle_without_asr():
    from test_voice_realtime import setup_session, wait_for
    engine,runtime,voice,events,models=setup_session()
    engine.begin(ManualQuestion('请陪我聊聊。'))
    job=engine.active;wait_for(job.producer_done.is_set)
    assert 'asr' not in events and 'tts' in events
    assert job.row['origin']=='manual' and job.row['input']=='请陪我聊聊。'
    assert job.row['asr_call'] is None and job.row['input_audio_seconds']==0


def test_manual_question_cannot_start_mic_or_submit_before_session():
    from test_voice_realtime import setup_session
    engine,runtime,voice,events,models=setup_session()
    with pytest.raises(ValueError,match='session_not_started'):engine.submit_question('看图')
    assert engine.runtime.starts==0 and engine.runtime.input_queue.empty()
