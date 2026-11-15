"""Full-page transport, accounting and model-selected reads; no network/devices."""
from hashlib import sha256
import json
import pytest
import requests

from agent_service.voice_fetch import DeepSeekFetch, public_page_url, checked_fetch_price, user_page_urls
from agent_service.voice_capabilities import (CapabilitySettings,CompanionCapabilities,parse_read_urls)
from agent_service.voice_cloud import pending_voice_reservations
from test_voice_model_length import model_client,Response
from test_voice_capabilities import envelope

URL='https://example.com/article'
PRICE='Fetch 每 1,000 次成功请求 5元 网页正文 不计费'


@pytest.mark.parametrize('url',['file:///C:/x','http://localhost/a','http://localhost./a','http://example.local/x',
    'http://127.0.0.1/x','http://127.1/x','http://2130706433','http://0x7f.0.0.1','http://10.0.0.2',
    'http://169.254.169.254','http://[::1]/','https://u:p@example.com','https://@example.com',
    'https://example.com:0','https://example.com/a\nX','https://example.com\\other','https://internal/x'])
def test_nonpublic_or_credential_url_rejected_before_any_request(url):
    with pytest.raises(ValueError,match='url_invalid'):public_page_url(url)


def test_url_and_old_settings_compatibility_is_read_only(tmp_path):
    assert public_page_url(URL)==URL
    assert user_page_urls('请读 '+URL+'。然后回答。')==[URL]
    path=tmp_path/'cap.json';raw='{"schema":1,"search":null,"vision":"deepseek"}';path.write_text(raw)
    settings=CapabilitySettings(path);assert settings.read()['fetch']=='deepseek' and settings.read()['search'] is None
    assert path.read_text()==raw
    settings.save(search=False,vision=True,fetch=False)
    selected=CompanionCapabilities(settings).selected();assert selected['fetch'] is None
    settings.save(search=True,vision=False);assert settings.read()['fetch'] is None
    with pytest.raises(ValueError,match='provider_unavailable'):
        settings.save(search=True,vision=True,fetch=True)
        CompanionCapabilities(settings,fetch_providers={}).selected()


@pytest.mark.parametrize('mode',['ok','empty','403','404','402','500','bad_json','missing_content','network','bad_title'])
def test_fetch_exact_fee_zero_known_failure_unknown_blocks_and_no_retries(tmp_path,monkeypatch,mode):
    client,http=model_client(tmp_path,monkeypatch)
    http.get=lambda *a,**k:Response(PRICE.encode())
    calls=[]
    content='正文开始。'+'资料'*5000+'。正文末尾标记9761'
    def post(*a,**kw):
        calls.append(kw)
        if mode=='network':raise requests.Timeout()
        body=dict(title='标题',content=content if mode!='empty' else '')
        if mode=='missing_content':body=dict(title='缺正文')
        if mode=='bad_title':body['title']=123
        r=Response(b'broken' if mode=='bad_json' else json.dumps(body,ensure_ascii=False).encode())
        if mode.isdigit():
            r.status_code=int(mode);r.body=json.dumps(dict(error=dict(code='upstream_rejected',message='not logged'))).encode()
        return r
    http.post=post;provider=DeepSeekFetch()
    if mode in ('bad_json','missing_content','network','bad_title','402','500'):
        with pytest.raises(ValueError):provider.fetch(client,URL)
    else:
        page=provider.fetch(client,URL)
        assert page['available']==(mode=='ok') and not page['app_truncated']
        assert page['resolved_url'] is None
        if mode=='ok':assert page['content']==content and page['content_sha256']==sha256(content.encode()).hexdigest()
    assert len(calls)==1
    if mode in ('bad_json','missing_content','network'):
        assert provider.last_call['state']=='pending' and pending_voice_reservations(client.ledger.path)
        with pytest.raises(ValueError,match='prior_effect_unknown'):provider.fetch(client,'https://example.com/new')
        assert len(calls)==1
    else:
        assert provider.last_call['state']=='settled' and not pending_voice_reservations(client.ledger.path)
        assert provider.last_call['charged_micro']==(5000 if mode in ('ok','bad_title') else 0)


def test_changed_price_never_calls_paid_endpoint(tmp_path,monkeypatch):
    client,http=model_client(tmp_path,monkeypatch)
    http.get=lambda *a,**k:Response(PRICE.replace('5元','6元').encode())
    with pytest.raises(ValueError,match='price_changed'):DeepSeekFetch().fetch(client,URL)
    assert http.posts==[]


def test_registered_reader_can_be_replaced_by_configuration_without_core_changes(tmp_path):
    settings=CapabilitySettings(tmp_path/'custom.json')
    settings.path.write_text(json.dumps(dict(schema=1,search=None,vision=None,fetch='example_reader')))
    class Reader:pass
    assert isinstance(CompanionCapabilities(settings,fetch_providers={'example_reader':Reader}).selected()['fetch'],Reader)
    settings.save(search=False,vision=False,fetch=True)
    assert settings.read()['fetch']=='example_reader'
    with pytest.raises(ValueError,match='provider_unavailable'):CompanionCapabilities(settings).selected()


def full_caps(tmp_path,**kw):
    settings=CapabilitySettings(tmp_path/'cap.json');settings.save(search=True,vision=True,fetch=True)
    return CompanionCapabilities(settings,**kw)


def wire_plan(reply='',query=None,urls=None,policy=None):
    value=json.loads(envelope(reply,query,policy));value['web']['read_urls']=urls or []
    return json.dumps(value,ensure_ascii=False)


class FetchStub:
    last_call=None
    reads=[]
    def fetch(self,client,url):
        self.reads.append(url);self.last_call=dict(state='settled',reservation_id='fetched-'+url)
        content='原文'+('完整内容'*1500)+'末尾唯一标记8126'
        return dict(url=url,title='真正的正文标题',content=content,available=True,
            content_characters=len(content),content_sha256=sha256(content.encode()).hexdigest(),
            retrieval_method='test_fetch',error=None,resolved_url=None)


def sequence_client(tmp_path,monkeypatch,responses):
    client,http=model_client(tmp_path,monkeypatch)
    original=http.post
    def post(*a,**kw):
        result=original(*a,**kw)
        obj=json.loads(result.body);obj['choices'][0]['message']['content']=responses[len(http.posts)-1]
        result.body=json.dumps(obj,ensure_ascii=False).encode();return result
    http.post=post;return client,http


def test_direct_link_full_body_is_sent_once_no_search_and_keeps_user_policy(tmp_path,monkeypatch):
    policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='用户问完等新互动')
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL],policy=policy),wire_plan('正文末尾是8126[1]。')])
    FetchStub.reads=[]
    assert client.reply('陪聊',[],'请读 '+URL,initiative_context={'enabled':True},
        capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}))=='正文末尾是8126[1]。'
    sent=json.loads(http.posts[1]['messages'][1]['content'])
    assert len(sent['web_pages'][0]['content'])>1000 and sent['web_pages'][0]['content'].endswith('8126')
    assert 'initiative_context' not in sent and client.last_initiative==policy
    assert [r['stage'] for r in client.last_calls]==['route_or_reply','fetch','grounded_reply']
    assert client.last_sources[0]['read_status']=='read' and 'content' not in client.last_sources[0]
    assert client.last_calls[-1]['web_pages'][0]['content_characters']==len(sent['web_pages'][0]['content'])


@pytest.mark.parametrize('stop',[None,'selecting_webpages','reading_webpage','thinking_after_read'])
def test_search_select_fetch_grounded_reply_with_new_stage_admission(tmp_path,monkeypatch,stop):
    from test_voice_capabilities import SearchStub
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(query='查官方资料'),
        wire_plan(urls=['https://example.com']),wire_plan('根据原文回答[1]。')])
    FetchStub.reads=[]
    def admit(stage):
        assert client.last_calls[-1]['state']=='settled'
        if stage==stop:raise ValueError('interrupted_before_new_stage')
    kw=dict(capabilities=full_caps(tmp_path,search_providers={'deepseek':SearchStub},
        fetch_providers={'deepseek':FetchStub}),admit_extra=admit)
    if stop:
        with pytest.raises(ValueError,match='interrupted_before_new_stage'):client.reply('陪聊',[],'查资料',**kw)
        assert len(FetchStub.reads)==int(stop=='thinking_after_read')
    else:
        assert client.reply('陪聊',[],'查资料',**kw)=='根据原文回答[1]。'
        assert [r['stage'] for r in client.last_calls]==['route_or_reply','search','web_reasoning','fetch','grounded_reply']
        selection=json.loads(http.posts[1]['messages'][1]['content'])
        assert 'initiative_context' not in selection and FetchStub.reads==['https://example.com']
        assert json.loads(http.posts[2]['messages'][1]['content'])['search_context']['full_pages_read']
    assert not client._initiative_json


def test_forged_user_target_or_selection_never_fetches(tmp_path,monkeypatch):
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL])])
    FetchStub.reads=[]
    with pytest.raises(ValueError,match='source_unapproved'):
        client.reply('陪聊',[],'普通问题没有链接',capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}))
    assert not FetchStub.reads
    with pytest.raises(ValueError,match='plan_invalid'):parse_read_urls([URL,URL])
    with pytest.raises(ValueError,match='plan_invalid'):parse_read_urls([URL+'#a',URL+'#b'])
    assert len(parse_read_urls(['https://example.com/'+str(i) for i in range(8)]))==8


def test_rejected_page_never_generates_answer_from_snippets(tmp_path,monkeypatch):
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL]),wire_plan('这只是模型的猜测[1]。')])
    class Blocked(FetchStub):
        def fetch(self,client,url):
            page=super().fetch(client,url)
            page.update(available=False,content='',content_sha256=None,content_characters=0,error='http_403')
            return page
    reply=client.reply('陪聊',[],'请阅读全文 '+URL,capabilities=full_caps(tmp_path,fetch_providers={'deepseek':Blocked}))
    assert '没有读到网页正文' in reply and len(http.posts)==2
    assert client.last_sources[0]['read_status']=='unavailable'


def test_interrupt_between_two_reads_does_not_start_second(tmp_path,monkeypatch):
    other='https://example.com/next'
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL,other])]);FetchStub.reads=[]
    def admit(stage):
        if stage=='reading_webpage' and FetchStub.reads:raise ValueError('interrupted_after_first_receipt')
    with pytest.raises(ValueError,match='interrupted_after_first_receipt'):
        client.reply('陪聊',[],'请比较 '+URL+' 和 '+other,
            capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}),admit_extra=admit)
    assert FetchStub.reads==[URL] and len(http.posts)==1 and client.last_calls[-1]['stage']=='fetch'


def test_unapproved_selected_target_is_rejected_before_fetch(tmp_path,monkeypatch):
    from test_voice_capabilities import SearchStub
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(query='查资料'),wire_plan(urls=[URL])])
    FetchStub.reads=[]
    with pytest.raises(ValueError,match='source_unapproved'):
        client.reply('陪聊',[],'查询资料',capabilities=full_caps(tmp_path,search_providers={'deepseek':SearchStub},
            fetch_providers={'deepseek':FetchStub}))
    assert FetchStub.reads==[] and len(http.posts)==2


def test_confirmed_unreadable_source_can_choose_another_without_replay(tmp_path,monkeypatch):
    other='https://example.com/alternative'
    from test_voice_capabilities import SearchStub
    class SearchTwo(SearchStub):
        def search(self,client,query):
            context=super().search(client,query)
            context['sources'].append(dict(id=2,url=other,title='其他来源',summary='摘要',snippet='简介'))
            return context
    class FirstBlocked(FetchStub):
        def fetch(self,client,url):
            page=super().fetch(client,url)
            if url=='https://example.com':page.update(available=False,content='',content_characters=0,content_sha256=None,error='http_404')
            return page
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(query='查询'),
        wire_plan(urls=['https://example.com']),wire_plan(urls=[other]),wire_plan('从第二个原文得知[2]。')])
    FetchStub.reads=[]
    assert client.reply('陪聊',[],'查资料读全文',capabilities=full_caps(tmp_path,
        search_providers={'deepseek':SearchTwo},fetch_providers={'deepseek':FirstBlocked}))=='从第二个原文得知[2]。'
    assert FetchStub.reads==['https://example.com',other]
    second=json.loads(http.posts[2]['messages'][1]['content'])
    assert 'max_fetch_pages' not in second and len(second['unread_sources'])==1
    final=json.loads(http.posts[3]['messages'][1]['content'])
    assert len(final['web_pages'])==2 and final['web_pages'][1]['content'].endswith('8126')


def test_model_reads_eight_pages_in_nine_generations_without_page_or_round_ceiling(tmp_path,monkeypatch):
    urls=['https://example.com/page-'+str(i) for i in range(8)]
    responses=[wire_plan(urls=[url]) for url in urls]+[wire_plan('八篇已经足够，按正文回答[8]。')]
    client,http=sequence_client(tmp_path,monkeypatch,responses);FetchStub.reads=[]
    assert client.reply('陪聊',[],'请对比这些网页：'+' '.join(urls),
        capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}))=='八篇已经足够，按正文回答[8]。'
    assert FetchStub.reads==urls and len(http.posts)==9 and len(client.last_sources)==8
    assert client.calls==9 and client._model_call_limit() is None
    assert len(client.last_calls[-1]['web_pages'])==8
    assert all('max_fetch_pages' not in json.loads(p['messages'][1]['content']) for p in http.posts)


def test_model_can_end_after_one_page_with_other_candidates_left(tmp_path,monkeypatch):
    other='https://example.com/not-needed'
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL]),wire_plan('已读这篇就足够[1]。')])
    FetchStub.reads=[]
    assert client.reply('陪聊',[],'这些供参考 '+URL+' '+other,
        capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}))=='已读这篇就足够[1]。'
    assert FetchStub.reads==[URL] and len(http.posts)==2


def test_repeat_page_is_rejected_without_replaying_paid_read(tmp_path,monkeypatch):
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(urls=[URL]),wire_plan(urls=[URL])]);FetchStub.reads=[]
    with pytest.raises(ValueError,match='already_attempted'):
        client.reply('陪聊',[],'请读 '+URL,capabilities=full_caps(tmp_path,fetch_providers={'deepseek':FetchStub}))
    assert FetchStub.reads==[URL] and len(http.posts)==2


def test_model_can_refine_search_after_reading_instead_of_stopping_at_first_batch(tmp_path,monkeypatch):
    from test_voice_capabilities import SearchStub
    class MoreSearch(SearchStub):
        queries=[]
        def search(self,client,query):
            self.queries.append(query);context=super().search(client,query)
            if len(self.queries)>1:context['sources'][0]['url']=URL
            return context
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(query='第一批资料'),
        wire_plan(urls=['https://example.com']),wire_plan(query='补充另一批资料'),
        wire_plan(urls=[URL]),wire_plan('合并两批原文作答[1][2]。')])
    FetchStub.reads=[];MoreSearch.queries=[]
    assert client.reply('陪聊',[],'充分查阅后回答',capabilities=full_caps(tmp_path,
        search_providers={'deepseek':MoreSearch},fetch_providers={'deepseek':FetchStub}))=='合并两批原文作答[1][2]。'
    assert MoreSearch.queries==['第一批资料','补充另一批资料'] and FetchStub.reads==['https://example.com',URL]
    assert len(client.last_calls[-1]['web_pages'])==2


def test_repeated_search_is_rejected_before_another_search_call(tmp_path,monkeypatch):
    from test_voice_capabilities import SearchStub
    class CountingSearch(SearchStub):
        calls=0
        def search(self,client,query):
            type(self).calls+=1;return super().search(client,query)
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan(query='同一查询'),wire_plan(query='同一查询')])
    CountingSearch.calls=0
    with pytest.raises(ValueError,match='query_already_attempted'):
        client.reply('陪聊',[],'查资料',capabilities=full_caps(tmp_path,search_providers={'deepseek':CountingSearch}))
    assert CountingSearch.calls==1 and len(http.posts)==2


def test_shared_desktop_model_keeps_its_original_call_budget(tmp_path,monkeypatch):
    from agent_service.model import CloudClient
    client,http=sequence_client(tmp_path,monkeypatch,[wire_plan('已回答。')]*6)
    client._model_call_limit=CloudClient._model_call_limit.__get__(client)
    for i in range(6):client.reply('陪聊',[],'第'+str(i)+'次',capabilities=full_caps(tmp_path))
    with pytest.raises(ValueError,match='model_call_limit'):
        client.reply('陪聊',[],'不应再派发',capabilities=full_caps(tmp_path))
    assert len(http.posts)==6 and not pending_voice_reservations(client.ledger.path)
