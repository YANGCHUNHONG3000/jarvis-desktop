"""Explicit DeepSeek/Doubao voice profile; frozen voice Runtime is unchanged.

All paid effects use the existing ledger. HTTP and WebSocket are application-
direct, TLS verified, and never retried. Unknown voice reservations stop new
voice calls across processes without changing any prior ledger entries.
"""
import asyncio
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import gzip
import math
from pathlib import Path
import re
import ssl
import time
import uuid

from filelock import FileLock, Timeout as LockTimeout
import requests
import websockets

from .budget import BudgetLedger
from .voice_paths import data_path, isolated, model_permission
from .voice_credentials import read_key
from .model import CloudClient, ModelError
from . import model_policy

ROOT = Path(__file__).resolve().parents[1]
PERMISSION = data_path('agent_service/voice-cloud-permission.json')
DEFAULT_LEDGER = data_path('agent_service/model-budget.sqlite3')
MODEL_PERMISSION = model_permission()
PREFIX = 'voice-cloud:v1:'
ASR_URL = 'wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream'
ASR_RESOURCE = 'volc.bigasr.sauc.duration'
TTS_URL = 'https://openspeech.bytedance.com/api/v3/tts/unidirectional/sse'
PRICE_URL = 'https://docs.volcengine.com/docs/zh/doubao-voice/billing-instructions.md'
SPEAKER = 'zh_female_vv_uranus_bigtts'
ARTICLE_SPEAKERS = (SPEAKER, 'zh_male_m191_uranus_bigtts')
ASR_MICRO_PER_SECOND = 2000   # 7.2 CNY/hour ceiling; not an invoice.
TTS_MICRO_PER_CHAR = 1000    # 10 CNY/10k characters ceiling; not an invoice.
MAX_PCM = 16000 * 2 * 30


class VoiceCloudError(ValueError):
    pass


def _require(condition, code):
    if not condition:
        raise VoiceCloudError(code)


def read_permission(path=PERMISSION):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result, 'voice_permission_invalid')
            result[key] = value
        return result
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=unique)
    except (OSError, ValueError, UnicodeError):
        raise VoiceCloudError('voice_permission_invalid') from None
    expected = {'schema': 1, 'authorized': True, 'llm': 'deepseek-flash',
                'tts_resource': 'seed-tts-2.0',
                'speaker': SPEAKER, 'network': 'direct'}
    _require(type(value) is dict and all(value.get(k) == v and type(value.get(k)) is type(v)
             for k, v in expected.items()), 'voice_permission_invalid')
    _require(value.get('asr_resource') in (ASR_RESOURCE, 'volc.seedasr.sauc.duration'),
             'voice_permission_invalid')
    return value


def _key(path):
    try:
        value = read_key(path)
    except (OSError, ValueError):
        raise VoiceCloudError('voice_key_unavailable') from None
    _require(len(value) >= 20 and '\n' not in value and '\r' not in value, 'voice_key_unavailable')
    return value


def direct_session():
    session = requests.Session()
    session.trust_env = False
    session.proxies.clear()
    return session


def tts_request_bytes(text, speaker, control):
    params = {'text': text.strip(), 'speaker': speaker, 'audio_params': {'format': 'pcm', 'sample_rate': 24000}}
    if control is not None:
        params['audio_params']['speech_rate'] = control['speech_rate']
        params['additions'] = json.dumps({'context_texts': [control['context_text']]}, ensure_ascii=False)
    body = {'user': {'uid': 'jarvis-voice'}, 'req_params': params}
    return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def voice_row_digest(row):
    return sha256(json.dumps(row,sort_keys=True,separators=(',',':')).encode('utf-8')).hexdigest()


def _reviewed_402(row, ledger_path):
    """A user-authorized *new* task may pass one preserved, proven 402 rejection.

    This does not settle/reclassify the old row. Its request hash stays blocked
    independently in VoiceLedger.reserve, including after restarts.
    """
    ledger_path=Path(ledger_path).resolve()
    folder=ledger_path.parent/'voice-cloud-reviews'
    evidence_root=(ROOT/'validation/artifacts' if ledger_path==Path(DEFAULT_LEDGER).resolve()
                   else ledger_path.parent).resolve()
    def load(path):
        with Path(path).open('rb') as stream:data=stream.read(256*1024+1)
        _require(len(data)<=256*1024,'voice_review_invalid')
        def unique(pairs):
            value={}
            for key,item in pairs:
                _require(key not in value,'voice_review_invalid')
                value[key]=item
            return value
        return data,json.loads(data,object_pairs_hook=unique)
    def artifact(reference):
        path=Path(reference['path']).resolve()
        _require(path.is_relative_to(evidence_root),'voice_review_invalid')
        data,value=load(path)
        _require(sha256(data).hexdigest()==reference['sha256'],'voice_review_invalid')
        return value
    def available(value, expected):
        if value.get('http_status')!=200 or value.get('is_available') is not expected:return False
        for item in value.get('balance_infos',[]):
            amount=Decimal(item['total_balance'])
            if item.get('currency')=='CNY' and amount.is_finite() and (amount>0 if expected else amount<=0):
                return True
        return False
    try:
        _require(re.fullmatch(r'[0-9a-f]{32}',row['id']) is not None,'voice_review_invalid')
        _,review=load(folder/(row['id']+'.json'))
        _require(type(review.get('schema')) is int and review['schema']==1
            and review.get('authorization')=='user_authorized_fresh_task_only'
            and review.get('reservation_id')==row['id']
            and review.get('row_sha256')==voice_row_digest(row)
            and review.get('blocked_request_hash')==row['request_hash']
            and row['request_hash'].startswith(PREFIX+'llm:'),'voice_review_invalid')
        receipt=artifact(review['receipt'])
        _require(receipt.get('error')=='model_http_402' and receipt.get('ok') is False,
                 'voice_review_invalid')
        call=receipt['model_call']
        _require(call.get('reservation_id')==row['id'] and call.get('provider')=='deepseek'
            and call.get('model')=='deepseek-flash' and call.get('state')=='pending'
            and call.get('reserved_micro')==row['reserved_micro'],'voice_review_invalid')
        return available(artifact(review['before_balance']),False) and available(artifact(review['funded_balance']),True)
    except (OSError,ValueError,KeyError,TypeError,AttributeError,InvalidOperation):
        return False


def pending_voice_reservations(path=DEFAULT_LEDGER, *, include_reviewed=False):
    """Read-only status; never clears reservations or creates a database."""
    import sqlite3
    from .voice_rejection_review import reviewed_aliyun_404
    with sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True) as db:
        db.row_factory=sqlite3.Row
        rows=[dict(row) for row in db.execute('SELECT * FROM reservations '
            'WHERE charge_micro IS NULL AND substr(request_hash,1,?)=?', (len(PREFIX),PREFIX))]
    return [row['id'] for row in rows if include_reviewed or
            not (_reviewed_402(row,path) or reviewed_aliyun_404(row,path))]


class VoiceLedger(BudgetLedger):
    def __init__(self, kind, **kwargs):
        _require(kind in {'llm', 'asr', 'tts', 'search', 'fetch'}, 'voice_kind_invalid')
        self.kind = kind
        kwargs.setdefault('path', DEFAULT_LEDGER)
        super().__init__(**kwargs)

    def _effective_limit(self):
        if isolated() and self.path.resolve() == Path(DEFAULT_LEDGER).resolve():
            mode = model_policy.budget_mode(model_policy.read_permission(MODEL_PERMISSION))
            return None if mode == 'unlimited' else self.limit_micro
        return super()._effective_limit()

    def reserve(self, amount_micro, request_hash):
        bound_hash=PREFIX+self.kind+':'+request_hash
        with self._transaction(write=False) as db:
            old=db.execute('SELECT 1 FROM reservations WHERE request_hash=? '
                'AND charge_micro IS NULL LIMIT 1',(bound_hash,)).fetchone()
        _require(old is None,'voice_original_request_not_replayable')
        return super().reserve(amount_micro,bound_hash)


_paid_scope = ContextVar('jarvis_paid_voice_scope', default=None)


@contextmanager
def voice_stream_parent(ledger, reservation):
    """Only the current locked model request may lend admission to its TTS."""
    scope=_paid_scope.get()
    _require(scope is not None and scope['path']==ledger.path.resolve() and scope['kind']=='llm'
        and type(reservation) is str, 'voice_stream_scope_invalid')
    _require(set(pending_voice_reservations(ledger.path))=={reservation},'voice_prior_effect_unknown')
    previous=scope.get('parent');scope['parent']=reservation
    try:yield
    finally:scope['parent']=previous


@contextmanager
def paid_voice_scope(ledger):
    scope=_paid_scope.get()
    borrowed=(scope is not None and scope['path']==ledger.path.resolve() and scope['kind']=='llm'
        and ledger.kind=='tts' and scope.get('parent') is not None)
    if borrowed:
        _require(set(pending_voice_reservations(ledger.path))=={scope['parent']},'voice_prior_effect_unknown')
        token=_paid_scope.set(dict(path=scope['path'],kind='tts',parent=None))
        try:yield
        finally:_paid_scope.reset(token)
        return
    lock = FileLock(str(ledger.path) + '.voice.lock', timeout=0)
    try:
        lock.acquire()
    except LockTimeout:
        raise VoiceCloudError('voice_call_in_progress') from None
    try:
        _require(not pending_voice_reservations(ledger.path), 'voice_prior_effect_unknown')
        token=_paid_scope.set(dict(path=ledger.path.resolve(),kind=ledger.kind,parent=None))
        try:yield
        finally:_paid_scope.reset(token)
    finally:
        lock.release()


def checked_voice_prices(markdown, asr_resource=ASR_RESOURCE):
    asr_name = ('豆包流式语音识别模型2.0' if asr_resource=='volc.seedasr.sauc.duration' else '大模型流式语音识别')
    rows = {}
    for line in markdown.splitlines():
        cells = [c.strip().replace('\\-', '-') for c in line.strip().strip('|').split('|')]
        if len(cells) == 3 and cells[1] == '推理服务-API调用':
            if cells[0] in {asr_name, '豆包语音合成模型2.0'}:
                _require(cells[0] not in rows, 'voice_pricing_unrecognized')
                rows[cells[0]] = cells[2]
    limits = {asr_name: ('元/小时', Decimal('7.2')),
              '豆包语音合成模型2.0': ('元/万字符', Decimal('10'))}
    try:
        for name, (unit, ceiling) in limits.items():
            match = re.fullmatch(r'(\d+(?:\.\d+)?)' + re.escape(unit), rows.get(name, ''))
            _require(match is not None and 0 <= Decimal(match[1]) <= ceiling,
                     'voice_pricing_ceiling_changed')
    except InvalidOperation:
        raise VoiceCloudError('voice_pricing_unrecognized') from None
    return {'source': PRICE_URL, 'sha256': sha256(markdown.encode('utf-8')).hexdigest(),
            'published_rates': rows, 'accounting': 'conservative_ceiling_not_invoice'}


class VoicePrices:
    def __init__(self, session, *, stop=lambda: False, clock=time.monotonic, asr_resource=ASR_RESOURCE):
        self.session, self.stop, self.clock = session, stop, clock
        self.cached = None
        self.checked_at = 0
        self.asr_resource = asr_resource

    def check(self):
        _require(not self.stop(), 'voice_cancelled')
        if self.cached is not None and 0 <= self.clock() - self.checked_at < 300:
            return dict(self.cached)
        with self.session.get(PRICE_URL, proxies={}, verify=True, allow_redirects=False,
                              timeout=(5, 10), stream=True) as response:
            _require(response.status_code == 200, 'voice_pricing_unavailable')
            data = bytearray()
            for chunk in response.iter_content(8192):
                _require(not self.stop(), 'voice_cancelled')
                data.extend(chunk)
                _require(len(data) <= 256 * 1024, 'voice_pricing_too_large')
        try:
            self.cached = checked_voice_prices(bytes(data).decode('utf-8'), self.asr_resource)
        except UnicodeError:
            raise VoiceCloudError('voice_pricing_unrecognized') from None
        self.checked_at = self.clock()
        return dict(self.cached)


def sse_lines(response, stop, started):
    """Validate individual protocol frames, without a cumulative audio cutoff."""
    pending=bytearray()
    for chunk in response.iter_content(chunk_size=8192):
        _require(not stop(),'voice_cancelled')
        pending.extend(chunk)
        while True:
            end=pending.find(b'\n')
            if end<0:break
            _require(end<=2*1024*1024,'voice_tts_frame_too_large')
            line=bytes(pending[:end]).rstrip(b'\r');del pending[:end+1]
            yield line
        _require(len(pending)<=2*1024*1024,'voice_tts_frame_too_large')
    if pending:yield bytes(pending).rstrip(b'\r')


class VoiceDeepSeekClient(CloudClient):
    supports_reply_stream = True

    def _completion_body(self,body):
        if getattr(self,'_stream_receiver',None) is None:return body
        from .voice_streaming import stream_system
        body={**body,'stream':True,'stream_options':{'include_usage':True}}
        receiver=self._stream_receiver
        body['messages']=[{**body['messages'][0],'content':stream_system(body['messages'][0]['content'],
            initiative=getattr(receiver,'initiative_enabled',False),workbuddy=getattr(receiver,'workbuddy_enabled',False))},*body['messages'][1:]]
        return body

    def _read_completion(self,response,started):
        receiver=getattr(self,'_stream_receiver',None)
        if receiver is None:return super()._read_completion(response,started)
        from .voice_streaming import read_completion
        return read_completion(self,response,started,receiver)

    def complete_stream(self,system,payload,receiver):
        self._stream_receiver=receiver
        try:
            result=self.complete(system,payload,max_tokens=None)
            receiver.finish()
            return result
        finally:self._stream_receiver=None

    def __init__(self, *, voice_permission=PERMISSION, ledger=None, session=None,
                 permission_path=MODEL_PERMISSION, should_stop=lambda: False, **kwargs):
        self.voice_permission = Path(voice_permission)
        self.explicit_deadline = kwargs.get('deadline')
        ledger = ledger if ledger is not None else VoiceLedger('llm')
        _require(isinstance(ledger, VoiceLedger) and ledger.kind == 'llm', 'voice_ledger_invalid')
        session = session if session is not None else direct_session()
        session.trust_env = False
        session.proxies = {}
        super().__init__(ledger=ledger, session=session, key_path=ROOT/'DEEPSEEK_API_KEY.txt',
            permission_path=permission_path, should_stop=should_stop, **kwargs)

    def _permission(self):
        permit = super()._permission()  # Original shared budget authorization remains authoritative.
        if self.ledger.path.resolve() == Path(DEFAULT_LEDGER).resolve():
            _require(self.voice_permission.resolve() == PERMISSION.resolve(), 'voice_permission_mismatch')
        read_permission(self.voice_permission)
        return {**permit, 'provider': 'deepseek', 'model': 'deepseek-flash'}

    def _read_key(self, key_path):
        try:
            return read_key(key_path)
        except (OSError, ValueError):
            raise ModelError('model_key_unavailable') from None

    def _provider_managed_lengths(self):
        return True

    def _plain_text_reply(self):
        return True

    def _allow_provider_images(self):
        return getattr(self, '_vision_enabled', False)

    def _model_call_limit(self):
        # The companion's user-authorized research ends by model decision or
        # explicit stop, not a hidden six-generation ceiling.
        return None

    def _response_format(self):
        return {'type':'json_object'} if getattr(self,'_initiative_json',False) else None

    def _check_deadline(self, started=None, minimum=0):
        self._check_cancelled()
        now = self.clock()
        if self.explicit_deadline is not None and self.deadline-now <= minimum:
            raise ModelError('model_deadline')
        return now

    def _request_options(self, options, started, minimum=0):
        now = self._check_deadline(started, minimum)
        remaining = 35 if self.explicit_deadline is None else min(35, self.deadline-now)
        return {**options, 'timeout': (min(5, remaining), remaining)}

    def _read(self, response, started, limit=512*1024):
        # Metadata/price pages retain their protocol bound. A model completion
        # is governed by its advertised token/context capacity, not 512KB text.
        if self.last_call is not None and self.last_call.get('state') == 'pending':
            limit = None
        return super()._read(response, started, limit=limit)

    def reply(self, system, history, user, *, memory_context=None,acoustic_context=None,voice_persona=None,initiative_context=None,
              capabilities=None, images_png=None, admit_extra=None, workbuddy_turn=None,on_stream=None):
        _require(type(history) is list and type(user) is str and bool(user.strip()),
                 'voice_chat_input_invalid')
        from .voice_time import current_time_context, TIME_GUIDE
        self.last_time_context = current_time_context()
        content = {'history': history, 'user': user, 'time_context':self.last_time_context}
        if memory_context is not None:
            _require(type(memory_context) is dict, 'voice_memory_context_invalid')
            content['memory_context'] = memory_context
        if acoustic_context is not None:
            _require(type(acoustic_context) is dict,'voice_acoustic_context_invalid')
            content['acoustic_context']=acoustic_context
        if capabilities is not None:
            from .voice_capabilities import capability_reply
            return capability_reply(self, system, content, capabilities, images_png, voice_persona,
                initiative_context, admit_extra if admit_extra is not None else lambda stage: None,
                workbuddy_turn=workbuddy_turn,on_stream=on_stream)
        _require(not images_png, 'voice_vision_provider_required')
        if initiative_context is not None:
            from .voice_initiative_policy import POLICY, FEEDBACK_GUIDE
            content['initiative_context']=initiative_context
            system=system.replace('当前没有桌面工具或提醒权限。',
                '当前没有桌面工具；主动陪伴仅在获授权且当前会话开启时可运行，停止或关闭后不运行。')
            from .voice_expression import CONTROL_GUIDE
            system=system.replace(CONTROL_GUIDE,'')
            system+='\n'+POLICY+'\n'+FEEDBACK_GUIDE
        payload = json.dumps(content, ensure_ascii=False)
        self._initiative_json=initiative_context is not None
        try:
            with paid_voice_scope(self.ledger):
                result = self.complete(system+'\n'+TIME_GUIDE, payload, max_tokens=None)
        finally:self._initiative_json=False
        _require(type(result) is str and bool(result.strip()), 'voice_chat_reply_invalid')
        self.last_initiative=None
        self.last_initiative_status='disabled'
        if initiative_context is not None:
            from .voice_initiative_policy import parse_reply
            result,self.last_voice_control,self.last_initiative=parse_reply(result,voice_persona)
            self.last_initiative_status='parsed_json'
            return result.strip()
        self.last_voice_control=None
        if voice_persona is not None:
            from .voice_expression import parse_voice_reply
            result,self.last_voice_control=parse_voice_reply(result,voice_persona)
        return result.strip()

    def decide_initiative(self, context, history, persona, *, memory_context=None):
        from .voice_initiative_policy import POLICY, DECISION_GUIDE, strict_json
        from .voice_time import current_time_context, TIME_GUIDE
        self.last_time_context=current_time_context()
        payload=dict(initiative_context=context,history=history,time_context=self.last_time_context,
            memory_context=memory_context,persona=persona)
        self._initiative_json=True
        try:
            with paid_voice_scope(self.ledger):
                raw=self.complete(POLICY+'\n'+DECISION_GUIDE+'\n'+TIME_GUIDE,
                    json.dumps(payload,ensure_ascii=False),max_tokens=None)
        finally:self._initiative_json=False
        return strict_json(raw)

    def close(self):
        self.session.close()


class DoubaoVoice:
    def __init__(self, *, voice_permission=PERMISSION, ledger_path=DEFAULT_LEDGER,
                 session=None, connect=None, stop=lambda: False, prices=None):
        self.permission = Path(voice_permission)
        _require(Path(ledger_path).resolve() != Path(DEFAULT_LEDGER).resolve()
                 or self.permission.resolve() == PERMISSION.resolve(), 'voice_permission_mismatch')
        self.stop = stop
        self.session = session if session is not None else direct_session()
        self.session.trust_env = False
        self.session.proxies = {}
        self.connect = connect if connect is not None else websockets.connect
        self.prices = prices if prices is not None else VoicePrices(self.session, stop=stop)
        self.asr_ledger = VoiceLedger('asr', path=ledger_path)
        self.tts_ledger = VoiceLedger('tts', path=ledger_path)
        self.last_asr = self.last_tts = None

    def _prepare(self):
        permit = read_permission(self.permission)
        self._prepared_resource = permit['asr_resource']
        if isinstance(self.prices, VoicePrices) and self.prices.asr_resource != self._prepared_resource:
            self.prices.asr_resource = self._prepared_resource
            self.prices.cached = None
        _require(not self.stop(), 'voice_cancelled')
        return self.prices.check(), _key(ROOT/'VOLC_API_KEY.txt')

    def transcribe(self, pcm, *, emotion=False, request_id=None):
        _require(type(pcm) is bytes and 0 < len(pcm) <= MAX_PCM and len(pcm) % 2 == 0,
                 'voice_pcm_invalid')
        _require(type(emotion) is bool,'voice_asr_emotion_invalid')
        _require(request_id is None or type(request_id) is str and re.fullmatch(r'[0-9a-f]{32}',request_id) is not None,
                 'voice_asr_request_id_invalid')
        from .voice_emotion import asr_request
        encoded=json.dumps(asr_request(emotion)).encode('utf-8')
        request_id=request_id if request_id is not None else uuid.uuid4().hex
        # Local dependency failure must happen before any paid reservation.
        from asr.volc_core import _frame, _hdr, _audio_frame, _parse_server
        with paid_voice_scope(self.asr_ledger):
            prices, key = self._prepare()
            resource = self._prepared_resource
            _require(not self.stop(), 'voice_cancelled')
            seconds = math.ceil(len(pcm) / 32000)
            reserve = seconds * ASR_MICRO_PER_SECOND
            payload_hash = sha256(resource.encode()+pcm+(encoded if emotion else b'')).hexdigest()
            reservation = self.asr_ledger.reserve(reserve, payload_hash)
            self.last_asr = {'reservation_id':reservation, 'state':'pending', 'network':'direct',
                'tls_verified':True, 'endpoint':ASR_URL, 'resource':resource, 'prices':prices,
                'input_audio_seconds':len(pcm)/32000, 'reserved_micro':reserve,
                'input_sha256':sha256(pcm).hexdigest(),'request_id':request_id,
                'request_sha256':sha256(encoded).hexdigest(),'emotion_requested':emotion}
            try:
                async def bounded():
                    return await asyncio.wait_for(self._transcribe(pcm, key, encoded), timeout=40)
                text = asyncio.run(bounded())
                self.asr_ledger.settle(reservation, reserve,
                    {'kind':'doubao_asr', 'audio_seconds':len(pcm)/32000,
                     'billed_seconds_ceiling':seconds, 'micro_per_second_ceiling':ASR_MICRO_PER_SECOND,
                     'accounting':'conservative_ceiling_not_invoice'})
                self.last_asr.update(state='settled', charged_micro=reserve)
                return text
            except Exception as exc:
                self.last_asr['state'] = 'unknown'
                self.last_asr['error_type'] = type(exc).__name__
                response = getattr(exc, 'response', None)
                status = getattr(response, 'status_code', None)
                if type(status) is int:self.last_asr['http_status'] = status
                raise VoiceCloudError('voice_asr_unknown') from None

    async def _transcribe(self, pcm, key, encoded):
        from asr.volc_core import _frame, _hdr, _audio_frame, _parse_server
        request_id = self.last_asr['request_id']
        _require(sha256(encoded).hexdigest()==self.last_asr['request_sha256'],'voice_asr_request_changed')
        headers = {'X-Api-Key':key, 'X-Api-Resource-Id':self.last_asr['resource'],
                   'X-Api-Request-Id':request_id, 'X-Api-Connect-Id':uuid.uuid4().hex}
        started = time.monotonic()
        async with self.connect(ASR_URL, additional_headers=headers, proxy=None,
                ssl=ssl.create_default_context(), open_timeout=8, close_timeout=2,
                max_size=2*1024*1024) as ws:
            full = _frame(_hdr(1,0,1,1),gzip.compress(encoded))
            await asyncio.wait_for(ws.send(full), timeout=8)
            for offset in range(0, len(pcm), 6400):
                _require(not self.stop(), 'voice_cancelled')
                await asyncio.wait_for(ws.send(_audio_frame(pcm[offset:offset+6400],
                    last=offset+6400>=len(pcm))), timeout=8)
            while time.monotonic()-started < 30:
                _require(not self.stop(), 'voice_cancelled')
                blob = await asyncio.wait_for(ws.recv(), timeout=10)
                kind, flags, data = _parse_server(blob)
                if type(data) is dict and type(data.get('code')) is int:
                    self.last_asr['last_server_code'] = data['code']
                _require(kind == 9 and type(data) is dict and data.get('code',0) in (0,20000000),
                         'voice_asr_response_invalid')
                if flags & 2:
                    result = data.get('result')
                    _require(type(result) is dict and type(result.get('text')) is str,
                             'voice_asr_response_invalid')
                    self.last_asr['elapsed_seconds'] = round(time.monotonic()-started,3)
                    if self.last_asr['emotion_requested']:
                        from .voice_emotion import parse_emotion
                        self.last_asr['emotion']=parse_emotion(result,request_id=request_id,
                            pcm_sha256=self.last_asr['input_sha256'],audio_seconds=len(pcm)/32000)
                    return result['text'].strip()
        raise VoiceCloudError('voice_asr_final_missing')

    def synthesize(self, text, *, voice_control=None):
        yield from self._synthesize(text, SPEAKER, voice_control)

    def synthesize_article(self, text, *, speaker, voice_control):
        """The article caller supplies the stock voice selected for this reading."""
        _require(speaker in ARTICLE_SPEAKERS, 'article_speaker_invalid')
        yield from self._synthesize(text, speaker, voice_control)

    def _synthesize(self, text, speaker, voice_control):
        _require(type(text) is str and bool(text.strip()), 'voice_tts_input_invalid')
        text = text.strip()
        if voice_control is not None:
            _require(type(voice_control) is dict and set(voice_control)=={'speech_rate','context_text'}
                and type(voice_control['speech_rate']) is int and -50<=voice_control['speech_rate']<=100
                and type(voice_control['context_text']) is str and bool(voice_control['context_text'].strip()),
                'voice_tts_control_invalid')
        with paid_voice_scope(self.tts_ledger):
            prices, key = self._prepare()
            _require(not self.stop(), 'voice_cancelled')
            bound = len(text.encode('utf-8')) + 16
            reserve = bound * TTS_MICRO_PER_CHAR
            request_id = uuid.uuid4().hex
            encoded = tts_request_bytes(text, speaker, voice_control)
            reservation = self.tts_ledger.reserve(reserve, sha256(encoded).hexdigest())
            self.last_tts = {'reservation_id':reservation,'request_id':request_id,'state':'pending',
                'network':'direct','tls_verified':True,'endpoint':TTS_URL,'resource':'seed-tts-2.0',
                'speaker':speaker,'prices':prices,'reserved_micro':reserve,'input_characters':len(text)}
            if voice_control is not None:self.last_tts['voice_control']=dict(voice_control)
            started, total, final, reported = time.monotonic(), 0, False, None
            pcm_hash = sha256()
            headers = {'X-Api-Key':key,'X-Api-Resource-Id':'seed-tts-2.0',
                'X-Api-Request-Id':request_id,'X-Control-Require-Usage-Tokens-Return':'*',
                'Content-Type':'application/json'}
            try:
                with self.session.post(TTS_URL,data=encoded,headers=headers,proxies={},verify=True,
                        allow_redirects=False,timeout=(5,15),stream=True) as response:
                    self.last_tts['http_status'] = response.status_code
                    _require(response.status_code == 200,'voice_tts_http_failed')
                    self.last_tts['server_logid'] = response.headers.get('X-Tt-Logid','')
                    for line in sse_lines(response,self.stop,started):
                        _require(not self.stop(),'voice_cancelled')
                        _require(len(line)<=2*1024*1024,'voice_tts_frame_too_large')
                        if not line or line.startswith(b':') or line.startswith(b'event:'):
                            continue
                        _require(line.startswith(b'data:'),'voice_tts_frame_invalid')
                        frame = json.loads(line[5:].strip())
                        if type(frame) is dict and type(frame.get('code')) is int:
                            self.last_tts['last_server_code'] = frame['code']
                        _require(type(frame) is dict and type(frame.get('code')) is int
                                 and frame['code'] in (0,20000000),'voice_tts_response_invalid')
                        usage = frame.get('usage')
                        if usage is not None:
                            _require(type(usage) is dict and type(usage.get('text_words')) is int
                                     and 0<=usage['text_words']<=bound,'voice_tts_usage_invalid')
                            reported = usage['text_words']
                        if frame['code']==20000000:
                            _require(not final and not frame.get('data'),'voice_tts_final_invalid')
                            final=True
                            break
                        audio = frame.get('data')
                        if audio:
                            data = base64.b64decode(audio,validate=True)
                            _require(data and len(data)%2==0,'voice_tts_pcm_invalid')
                            total += len(data)
                            pcm_hash.update(data)
                            if total==len(data):self.last_tts['first_pcm_seconds']=round(time.monotonic()-started,3)
                            yield data
                _require(final and reported is not None and total>0,'voice_tts_final_or_pcm_missing')
                units = max(len(text),reported)
                cost = units*TTS_MICRO_PER_CHAR
                self.tts_ledger.settle(reservation,cost,{'kind':'doubao_tts','input_characters':len(text),
                    'reported_characters':reported,'micro_per_character_ceiling':TTS_MICRO_PER_CHAR,
                    'pcm_sha256':pcm_hash.hexdigest(),'pcm_bytes':total,
                    'accounting':'conservative_ceiling_not_invoice'})
                self.last_tts.update(state='settled',charged_micro=cost,output_pcm_bytes=total,
                    reported_characters=reported,pcm_sha256=pcm_hash.hexdigest(),
                    output_audio_seconds=total/48000,elapsed_seconds=round(time.monotonic()-started,3))
            except GeneratorExit:
                self.last_tts['state']='unknown'
                raise
            except Exception as exc:
                self.last_tts['state']='unknown'
                self.last_tts['error_type']=type(exc).__name__
                raise VoiceCloudError('voice_tts_unknown') from None

    def close(self):
        self.session.close()
