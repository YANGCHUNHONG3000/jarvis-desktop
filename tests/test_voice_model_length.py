"""Provider-managed reply size and uncapped audio stream; no network/devices."""
from copy import deepcopy
import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from agent_service import voice_cloud as vc, model as model_module
from agent_service.voice_reply_audio import ReplyAudioSpool, tts_transport_parts


POLICY = {'schema': 1, 'authorized': True, 'llm': 'deepseek-flash', 'asr_resource': vc.ASR_RESOURCE,
          'tts_resource': 'seed-tts-2.0', 'speaker': vc.SPEAKER, 'network': 'direct'}


class Response:
    status_code = 200
    headers = {}
    def __init__(self, body): self.body = body
    def iter_content(self, *args, **kwargs): yield self.body
    def close(self): pass
    def __enter__(self): return self
    def __exit__(self, *args): self.close()


def model_client(tmp_path, monkeypatch, *, reply='长'*1200, completion=1600, advance=None,
                 context=1048576, maximum=393216):
    permit = tmp_path/'voice.json'; permit.write_text(json.dumps(POLICY), encoding='utf-8')
    policy = tmp_path/'model.json'
    policy.write_text(json.dumps({'authorized': True, 'provider': 'openai', 'model': 'keep-desktop',
        'timezone': 'America/New_York', 'budget_mode': 'unlimited', 'daily_limit_cny': None,
        'rolling_limit_cny': None}), encoding='utf-8')
    key = tmp_path/'key.txt'; key.write_text('offline-only', encoding='utf-8')
    monkeypatch.setattr(model_module, 'checked_prices', lambda text: {'offline': True})
    class HTTP:
        trust_env, proxies = False, {}
        cookies = requests.cookies.RequestsCookieJar()
        def __init__(self): self.posts = []
        def get(self, url, **kwargs):
            return Response(json.dumps({'data': [{'id': model_module.MODEL,
                'context_window': context, 'max_output_tokens': maximum}]}).encode()
                if url.endswith('/models') else b'<html/>')
        def post(self, url, **kwargs):
            self.posts.append(json.loads(kwargs['data']))
            if advance: advance()
            return Response(json.dumps({'model': model_module.MODEL,
                'usage': {'prompt_tokens': 10, 'completion_tokens': completion, 'total_tokens': 10+completion},
                'choices': [{'finish_reason': 'stop', 'message': {'content': reply}}]},
                ensure_ascii=False).encode('utf-8'))
        def close(self): pass
    http = HTTP()
    client = vc.VoiceDeepSeekClient(voice_permission=permit,
        ledger=vc.VoiceLedger('llm', path=tmp_path/'ledger.db'), session=http, permission_path=policy)
    client.key_path = key
    return client, http


def test_voice_follows_provider_maximum_and_accepts_large_model_reply(tmp_path, monkeypatch):
    expected = '长'*200000  # Also exceeds the previous generic 512KB wire bound.
    client, http = model_client(tmp_path, monkeypatch, reply=expected, completion=150000)
    assert client.reply('请按用户要求回答。', [], '请展开。') == expected
    assert http.posts[0]['max_tokens'] == 393216
    assert 'response_format' not in http.posts[0]
    assert client.last_call['output_policy'] == 'provider_maximum'
    assert client.last_call['state'] == 'settled'
    assert client.last_call['usage']['completion_tokens'] == 150000


def test_initiative_uses_json_wire_mode_and_preserves_long_spoken_body(tmp_path,monkeypatch):
    body='完整故事。'*3000
    policy=dict(facts=[],quiet=dict(mode='keep',until=None,evidence=''),next_review_at=None,strategy='等待')
    raw=json.dumps(dict(reply=body,voice=dict(style='warm',speech_rate=-5),initiative=policy),ensure_ascii=False)
    client,http=model_client(tmp_path,monkeypatch,reply=raw,completion=20000)
    assert client.reply('陪聊',[],'讲故事',voice_persona={'styles':{'warm':'温暖'}},initiative_context={'enabled':True})==body
    assert http.posts[0]['response_format']=={'type':'json_object'}
    assert http.posts[0]['max_tokens']==393216 and client.last_initiative==policy
    assert client.last_voice_control['speech_rate']==-5 and client._response_format() is None


def test_initiative_quiet_can_return_empty_speech_without_inventing_pcm(tmp_path,monkeypatch):
    policy=dict(facts=[],quiet=dict(mode='hold',until=None,evidence='请不要打扰我'),next_review_at=None,strategy='安静')
    raw=json.dumps(dict(reply='',voice=dict(style='warm',speech_rate=0),initiative=policy),ensure_ascii=False)
    client,http=model_client(tmp_path,monkeypatch,reply=raw,completion=120)
    assert client.reply('陪聊',[],'请不要打扰我',initiative_context={'enabled':True})==''
    assert client.last_initiative['quiet']['mode']=='hold' and len(http.posts)==1


def test_autonomous_decision_has_json_format_and_provider_managed_output(tmp_path,monkeypatch):
    raw=json.dumps(dict(action='wait',reason='用户需要安静',next_review_at=None,speech='',style='warm',speech_rate=0,source_ids=[]))
    client,http=model_client(tmp_path,monkeypatch,reply=raw,completion=90)
    value=client.decide_initiative({'enabled':True},[],{'styles':{'warm':'温暖'}})
    assert value['action']=='wait' and http.posts[0]['response_format']=={'type':'json_object'}
    assert client.last_call['state']=='settled' and client._response_format() is None


def test_long_history_and_user_text_are_not_silently_cut(tmp_path, monkeypatch):
    client, http = model_client(tmp_path, monkeypatch)
    history = [{'role': 'assistant' if i % 2 else 'user', 'content': '上下文'*1500} for i in range(20)]
    original = deepcopy(history)
    user = '继续'*1000
    client.reply('请回答。', history, user)
    sent = json.loads(http.posts[0]['messages'][1]['content'])
    assert sent.pop('time_context')['utc_offset']=='+08:00'
    assert sent == {'history': original, 'user': user} and history == original


def test_model_active_response_is_not_stopped_at_old_total_deadline(tmp_path, monkeypatch):
    now = [0.0]
    client, _ = model_client(tmp_path, monkeypatch, advance=lambda: now.__setitem__(0, 180.0))
    client.clock = lambda: now[0]
    assert len(client.reply('请回答。', [], '讲一个故事。')) == 1200
    assert client.last_call['elapsed_seconds'] == 180


def test_shared_desktop_client_does_not_opt_into_unset_lengths():
    assert model_module.CloudClient()._provider_managed_lengths() is False
    assert model_module.CloudClient()._plain_text_reply() is False


def test_voice_tracks_new_supplier_capacity_instead_of_static_constants(tmp_path, monkeypatch):
    client, http = model_client(tmp_path, monkeypatch, context=2097152, maximum=524288)
    client.reply('请回答。', [], '你好。')
    assert http.posts[0]['max_tokens'] == 524288


def test_tts_accepts_long_text_and_more_than_ninety_seconds(tmp_path, monkeypatch):
    import base64
    now = [0.0]
    monkeypatch.setattr(vc, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(vc, '_key', lambda path: 'offline-only')
    permit = tmp_path/'voice.json'; permit.write_text(json.dumps(POLICY), encoding='utf-8')
    text = '长音频验证。'*220
    packet = b'\1\0'*48000  # Two seconds at 24kHz/mono/16bit.
    class Stream(Response):
        def iter_content(self, **kwargs):
            for _ in range(100):
                now[0] += 2
                yield b'data: '+json.dumps({'code': 0, 'data': base64.b64encode(packet).decode()}).encode()+b'\n'
            yield b'data: '+json.dumps({'code': 20000000, 'usage': {'text_words': len(text)}}).encode()+b'\n'
    http = SimpleNamespace(trust_env=False, proxies={}, post=lambda *a, **k: Stream(b''), close=lambda: None)
    voice = vc.DoubaoVoice(voice_permission=permit, ledger_path=tmp_path/'ledger.db', session=http,
        prices=SimpleNamespace(check=lambda: {'offline': True}))
    total = sum(len(data) for data in voice.synthesize(text))
    assert len(text) > 1000 and total/48000 == 200
    assert voice.last_tts['elapsed_seconds'] == 200 and voice.last_tts['state'] == 'settled'


def test_spool_keeps_long_pcm_exact_without_a_total_size_limit():
    spool = ReplyAudioSpool()
    block = b'\1\0'*48000
    for _ in range(100): spool.append(block)
    spool.finish(True)
    assert sum(len(data) for data in spool.packets(lambda: False)) == len(block)*100
    assert spool.success
    spool.close()
    assert spool.closed


def test_spool_reader_can_be_interrupted_before_network_producer_finishes():
    spool = ReplyAudioSpool()
    stopped = threading.Event()
    done = threading.Event()
    def read():
        list(spool.packets(stopped.is_set))
        done.set()
    thread = threading.Thread(target=read)
    thread.start()
    stopped.set()
    assert done.wait(1)
    # The already paid generation can still be drained and accounted separately.
    spool.append(b'\1\0'*240)
    spool.finish(True)
    thread.join()
    spool.close()


def test_spool_reader_preserves_streamed_packet_order():
    spool = ReplyAudioSpool()
    result = []
    thread = threading.Thread(target=lambda: result.extend(spool.packets(lambda: False)))
    thread.start()
    for i in range(40): spool.append(bytes([i, 0])*240)
    spool.finish(True)
    thread.join(2)
    spool.close()
    assert b''.join(result) == b''.join(bytes([i, 0])*240 for i in range(40))


@pytest.mark.parametrize('kind', ['punctuation', 'unbroken', 'whitespace'])
def test_transport_parts_never_shorten_or_replace_the_model_text(kind):
    text = {'punctuation': '这是第一段，接着讲第二段。\n'*200,
            'unbroken': '连续内容'*1000, 'whitespace': 'a   b\n\n\t'*500}[kind]
    parts = list(tts_transport_parts(text))
    assert ''.join(parts) == text and len(parts) > 1
