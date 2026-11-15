"""Explicitly authorized Aliyun voice cloning for recorded-input validation.

No production voice selection, microphone access, retries or secret persistence.
Reuses the existing direct HTTP client, shared voice lock and budget ledger.
"""
import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import time
import uuid
import wave

from .voice_cloud import VoiceCloudError, VoiceLedger, paid_voice_scope, direct_session

BASE = 'https://dashscope.aliyuncs.com/api/v1'
MODEL = 'cosyvoice-v3.5-flash'
RETIRED_MODEL = 'qwen3-tts-vc-2026-01-22'
PRICE_SOURCE = 'https://help.aliyun.com/zh/model-studio/model-pricing'
CLONE_RESERVE_MICRO = 1  # Free creation; the shared ledger requires a positive reservation.
SYNTH_MICRO_PER_CHARACTER = 100  # Conservative CNY 1/10k, not a supplier invoice.


def require(ok, code):
    if not ok:
        raise VoiceCloudError(code)


def wav_pcm(data):
    try:
        with wave.open(io.BytesIO(data), 'rb') as audio:
            channels, width, rate = audio.getnchannels(), audio.getsampwidth(), audio.getframerate()
            pcm = audio.readframes(audio.getnframes())
    except (ValueError, wave.Error, EOFError):
        raise VoiceCloudError('clone_wav_invalid') from None
    require(channels == 1 and width == 2 and rate >= 16000 and bool(pcm), 'clone_wav_invalid')
    return pcm, rate


class AliyunVoiceClone:
    def __init__(self, *, key_path, authorization_path, ledger_path, session=None, connector=None):
        self.key_path, self.authorization_path = Path(key_path), Path(authorization_path)
        self.ledger = VoiceLedger('tts', path=ledger_path)
        self.session = session if session is not None else direct_session()
        require(self.session.trust_env is False and not self.session.proxies, 'clone_direct_required')
        self.last_call = None
        self.connector = connector

    def permission(self):
        try:
            permit = json.loads(self.authorization_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            raise VoiceCloudError('clone_authorization_missing') from None
        require(type(permit) is dict, 'clone_authorization_invalid')
        require(permit.get('target_model') != RETIRED_MODEL, 'clone_model_retired')
        require(type(permit.get('schema')) is int and permit['schema'] == 1
                and permit.get('authorized') is True and permit.get('purpose') == 'test_input_only'
                and permit.get('target_model') == MODEL
                and type(permit.get('reference_sha256')) is str
                and re.fullmatch('[0-9a-f]{64}', permit['reference_sha256']), 'clone_authorization_invalid')
        return permit

    def _key(self):
        try:
            key = self.key_path.read_text(encoding='utf-8-sig').strip()
        except OSError:
            raise VoiceCloudError('clone_key_unavailable') from None
        # A key can contain dot-separated components. Never truncate its prefix.
        require(bool(re.fullmatch(r'sk-[A-Za-z0-9._-]+', key)), 'clone_key_invalid')
        return key

    def _paid(self, path, body, reserve, validate):
        self.permission()
        key = self._key()
        encoded = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.last_call = None
        with paid_voice_scope(self.ledger):
            reservation = self.ledger.reserve(reserve, sha256(encoded).hexdigest())
            self.last_call = dict(provider='aliyun', model=body['model'], reservation_id=reservation,
                state='pending', network='direct', tls_verified=True, reserved_micro=reserve,
                accounting='conservative_ceiling_not_invoice', price_source=PRICE_SOURCE)
            started = time.monotonic()
            with self.session.post(BASE+path, headers={'Authorization': 'Bearer '+key,
                    'Content-Type': 'application/json'}, data=encoded, stream=True,
                    timeout=(5,60), allow_redirects=False, proxies={}) as response:
                self.last_call['http_status'] = response.status_code
                content = bytearray()
                for chunk in response.iter_content(8192):
                    content.extend(chunk)
                    require(len(content) <= 8*1024*1024, 'clone_control_response_too_large')
                try:
                    result = json.loads(content)
                except ValueError:
                    raise VoiceCloudError('clone_api_response_invalid') from None
                self.last_call['response_sha256'] = sha256(content).hexdigest()
                if response.status_code != 200:
                    self.last_call.update(server_code=result.get('code'), request_id=result.get('request_id'),
                        server_message=str(result.get('message','')).replace(key,'[REDACTED]'))
                    raise VoiceCloudError('clone_api_http_failed')
            require(type(result) is dict and type(result.get('request_id')) is str
                    and bool(result['request_id']) and not result.get('code'), 'clone_api_response_invalid')
            charge, usage = validate(result)
            self.ledger.settle(reservation, charge, usage)
            self.last_call.update(state='settled', request_id=result['request_id'], usage=usage,
                charged_micro=charge, elapsed_seconds=round(time.monotonic()-started,3))
            return result

    def create(self, reference):
        data = Path(reference).read_bytes()
        require(sha256(data).hexdigest() == self.permission()['reference_sha256'], 'clone_source_changed')
        pcm, rate = wav_pcm(data)
        require(10 <= len(pcm)/(2*rate) <= 20, 'clone_reference_duration_invalid')
        body = {'model':'voice-enrollment','input':{'action':'create_voice','target_model':MODEL,
            'prefix':'jarvisme','language_hints':['zh'],'max_prompt_audio_length':16,
            'audio':'data:audio/wav;base64,'+base64.b64encode(data).decode('ascii')}}
        def validate(result):
            voice_id = result.get('output',{}).get('voice_id')
            require(type(voice_id) is str and voice_id.startswith(MODEL+'-'), 'clone_creation_incomplete')
            return 0, {'provider':'aliyun','operation':'clone','created_voices':1,
                'accounting_basis':'official_free_creation_with_confirmed_voice_id'}
        result = self._paid('/services/audio/tts/customization', body, CLONE_RESERVE_MICRO, validate)
        return result['output']['voice_id']

    def synthesize(self, text, voice):
        require(type(text) is str and bool(text.strip()) and len(text) <= 600, 'clone_test_text_invalid')
        require(type(voice) is str and voice.startswith(MODEL+'-'), 'clone_voice_invalid')
        require(self.permission().get('voice') == voice, 'clone_selected_voice_mismatch')
        key, task_id = self._key(), uuid.uuid4().hex
        body = {'model':MODEL,'voice':voice,'text':text}
        reserve = len(text.encode('utf-8'))*SYNTH_MICRO_PER_CHARACTER
        connector = self.connector
        if connector is None:
            from websockets.sync.client import connect
            connector = connect
        with paid_voice_scope(self.ledger):
            reservation = self.ledger.reserve(reserve, sha256(json.dumps(body,ensure_ascii=False).encode()).hexdigest())
            self.last_call = dict(provider='aliyun',model=MODEL,reservation_id=reservation,state='pending',
                task_id=task_id,network='direct',tls_verified=True,reserved_micro=reserve,price_source=PRICE_SOURCE,
                accounting='conservative_ceiling_not_invoice')
            started = time.monotonic()
            with connector('wss://dashscope.aliyuncs.com/api-ws/v1/inference',proxy=None,
                    additional_headers={'Authorization':'Bearer '+key},open_timeout=5,
                    close_timeout=5,max_size=2*1024*1024) as connection:
                def send(action,payload):
                    connection.send(json.dumps({'header':{'action':action,'task_id':task_id,'streaming':'duplex'},
                        'payload':payload},ensure_ascii=False))
                send('run-task',{'task_group':'audio','task':'tts','function':'SpeechSynthesizer','model':MODEL,
                    'parameters':{'text_type':'PlainText','voice':voice,'format':'pcm','sample_rate':24000,
                        'volume':50,'rate':1,'pitch':1},'input':{}})
                pcm, admitted, count = bytearray(), False, None
                while True:
                    message = connection.recv(timeout=30)
                    if isinstance(message,bytes):
                        require(admitted and bool(message) and len(message)%2==0,'clone_pcm_invalid')
                        pcm.extend(message)
                        continue
                    event = json.loads(message)
                    header, payload = event.get('header',{}),event.get('payload',{})
                    require(header.get('task_id')==task_id,'clone_task_mismatch')
                    kind = header.get('event')
                    if kind=='task-started':
                        require(not admitted,'clone_task_started_twice')
                        admitted=True
                        send('continue-task',{'input':{'text':text}})
                        send('finish-task',{'input':{}})
                    elif kind=='task-failed':
                        self.last_call['server_code']=header.get('error_code')
                        raise VoiceCloudError('clone_task_failed')
                    elif kind=='task-finished':
                        require(admitted,'clone_task_not_started')
                        self.last_call['server_request_id']=header.get('attributes',{}).get('request_uuid')
                        count = payload.get('usage',{}).get('characters')
                        require(type(count) is int and count>0,'clone_usage_missing')
                        break
                    else:
                        require(kind=='result-generated','clone_event_invalid')
            require(bool(pcm),'clone_no_pcm')
            charge = count*SYNTH_MICRO_PER_CHARACTER
            usage = {'provider':'aliyun','operation':'test_synthesis','characters':count}
            self.ledger.settle(reservation,charge,usage)
            self.last_call.update(state='settled',usage=usage,charged_micro=charge,pcm_bytes=len(pcm),
                audio_seconds=len(pcm)/48000,sample_rate=24000,no_pcm=False,
                elapsed_seconds=round(time.monotonic()-started,3))
        result = io.BytesIO()
        with wave.open(result,'wb') as output:
            output.setnchannels(1);output.setsampwidth(2);output.setframerate(24000);output.writeframes(pcm)
        audio = result.getvalue()
        self.last_call['audio_sha256'] = sha256(audio).hexdigest()
        return audio

    def close(self):
        self.session.close()
