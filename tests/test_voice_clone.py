"""Aliyun cloned test-input provider: no network, microphone or paid calls."""
from hashlib import sha256
import io
import json

import pytest
import requests
import wave

from agent_service.voice_clone import AliyunVoiceClone, MODEL, RETIRED_MODEL


def wav(seconds=16):
    file=io.BytesIO()
    with wave.open(file,'wb') as audio:
        audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16000)
        audio.writeframes(b'\1\0'*int(seconds*16000))
    return file.getvalue()


class Response:
    status_code=200
    def __init__(self, content): self.content=content
    def iter_content(self, size): yield self.content
    def __enter__(self): return self
    def __exit__(self,*args): pass


@pytest.fixture
def setup(tmp_path):
    sample=tmp_path/'sample.wav';sample.write_bytes(wav())
    auth=tmp_path/'authorization.json'
    permit=dict(schema=1,authorized=True,purpose='test_input_only',target_model=MODEL,
        reference_sha256=sha256(sample.read_bytes()).hexdigest(),voice=MODEL+'-owner-test')
    auth.write_text(json.dumps(permit))
    key=tmp_path/'key.txt';key.write_text('sk-partone.parttwo.more.token')
    class HTTP:
        trust_env=False;proxies={}
        def __init__(self): self.posts=[];self.gets=[];self.override=None;self.fail=False
        def post(self,url,**kwargs):
            self.posts.append((url,kwargs))
            if self.fail: raise requests.ConnectionError('offline unknown')
            body=json.loads(kwargs['data'])
            data=self.override or {'request_id':'created-once','output':{'voice_id':permit['voice']}}
            return Response(json.dumps(data).encode())
        def get(self,url,**kwargs):
            self.gets.append((url,kwargs));return Response(wav(.5))
        def close(self): pass
    http=HTTP()
    class WS:
        def __init__(self): self.sent=[];self.index=0;self.mode='normal';self.options=None
        def __call__(self,*args,**kwargs): self.options=kwargs;return self
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def send(self,data): self.sent.append(json.loads(data))
        def recv(self,**kwargs):
            task=self.sent[0]['header']['task_id']
            kind=['task-started','binary','task-finished'][self.index];self.index+=1
            if self.mode=='foreign':task='another-task'
            if kind=='binary':return b'' if self.mode=='no-pcm' else b'\1\0'*12000
            payload={} if self.mode=='no-usage' else {'usage':{'characters':5}}
            return json.dumps({'header':{'task_id':task,'event':kind},'payload':payload})
    ws=WS();http.ws=ws
    client=AliyunVoiceClone(key_path=key,authorization_path=auth,ledger_path=tmp_path/'ledger.db',session=http,connector=ws)
    return client,http,sample,auth,permit


def test_create_uses_full_dotted_key_and_known_price(setup):
    client,http,sample,_,permit=setup
    assert client.create(sample)==permit['voice']
    _,options=http.posts[0]
    assert options['headers']['Authorization']=='Bearer sk-partone.parttwo.more.token'
    assert options['allow_redirects'] is False and options['proxies']=={}
    assert json.loads(options['data'])['input']['audio'].startswith('data:audio/wav;base64,')
    assert json.loads(options['data'])['model']=='voice-enrollment'
    assert len(json.loads(options['data'])['input']['prefix'])<=10
    assert client.last_call['state']=='settled' and client.last_call['charged_micro']==0


def test_source_hash_checked_before_any_paid_request(setup):
    client,http,sample,_,_=setup;sample.write_bytes(wav(15))
    with pytest.raises(ValueError,match='source_changed'): client.create(sample)
    assert not http.posts and client.last_call is None


@pytest.mark.parametrize('change',[{'authorized':False},{'purpose':'production_reply'},{'target_model':'another-model'}])
def test_authorization_scope_is_required(setup,change):
    client,http,sample,auth,permit=setup;auth.write_text(json.dumps({**permit,**change}))
    with pytest.raises(ValueError,match='authorization_invalid'): client.create(sample)
    assert not http.posts


def test_ambiguous_create_keeps_hold_and_never_retries(setup):
    client,http,sample,_,_=setup;http.fail=True
    with pytest.raises(requests.ConnectionError): client.create(sample)
    assert len(http.posts)==1 and client.last_call['state']=='pending'
    with pytest.raises(ValueError,match='prior_effect_unknown'): client.create(sample)
    assert len(http.posts)==1


def test_retired_asset_cannot_silently_create_again_or_migrate(setup):
    client,http,sample,auth,permit=setup
    auth.write_text(json.dumps({**permit,'target_model':RETIRED_MODEL}))
    with pytest.raises(ValueError,match='model_retired'):client.create(sample)
    assert not http.posts and client.last_call is None


def test_synthesis_returns_pcm_with_final_usage_and_direct_ws(setup):
    client,http,_,_,permit=setup
    audio=client.synthesize('这是一段测试。',permit['voice'])
    assert audio.startswith(b'RIFF') and client.last_call['pcm_bytes']>0
    assert client.last_call['state']=='settled' and client.last_call['charged_micro']==500
    assert http.ws.options['proxy'] is None
    assert http.ws.options['additional_headers']['Authorization']=='Bearer sk-partone.parttwo.more.token'
    assert [event['header']['action'] for event in http.ws.sent]==['run-task','continue-task','finish-task']


def test_different_selected_voice_is_rejected_before_payment(setup):
    client,http,_,_,_=setup
    with pytest.raises(ValueError,match='selected_voice_mismatch'):
        client.synthesize('测试。',MODEL+'-someone-else')
    assert not http.posts


@pytest.mark.parametrize('mode,code',[('foreign','task_mismatch'),('no-pcm','pcm_invalid'),('no-usage','usage_missing')])
def test_missing_final_proof_or_foreign_pcm_never_settles_or_retries(setup,mode,code):
    client,http,_,_,permit=setup;http.ws.mode=mode
    with pytest.raises(ValueError,match=code):client.synthesize('测试。',permit['voice'])
    assert client.last_call['state']=='pending' and client.ledger.snapshot()['held_micro']>0


def test_http_error_retains_server_evidence_without_the_secret(setup):
    client,http,sample,_,_=setup
    http.override={'code':'ModelNotFound','message':'Retired model','request_id':'rejected'}
    original=http.post
    def reject(*args,**kwargs):
        result=original(*args,**kwargs);result.status_code=404;return result
    http.post=reject
    with pytest.raises(ValueError,match='http_failed'):client.create(sample)
    assert client.last_call['server_code']=='ModelNotFound'
    assert client.last_call['request_id']=='rejected' and client.last_call['response_sha256']
    assert 'sk-partone' not in json.dumps(client.last_call)


def test_missing_creation_completion_proof_retains_hold(setup):
    client,http,sample,_,_=setup;http.override={'request_id':'unknown','output':{'voice':'name'},'usage':{}}
    with pytest.raises(ValueError,match='creation_incomplete'): client.create(sample)
    assert client.last_call['state']=='pending'
