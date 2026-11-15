"""Narrow, user-authorized fresh tasks after the retained Aliyun legacy 404.

Does not settle, release, reclassify or replay the original reservation.
Every unrelated unknown continues to block the original shared voice gate.
"""
from hashlib import sha256
import json
from pathlib import Path
import re

OLD_MODEL = 'qwen3-tts-vc-2026-01-22'
NEW_MODEL = 'cosyvoice-v3.5-flash'
NOTICE = 'https://www.alibabacloud.com/en/notice/model_studio_notice_of_retirement_for_selected_legacy_models_7d9'
LEGACY_SOURCE_SHA256 = '1afcd9d38af6f9954e29e6dfaeb43cf7ff93b186c4584603da993560822bf8c0'


def reviewed_aliyun_404(row, ledger_path):
    from .voice_cloud import DEFAULT_LEDGER, ROOT, PREFIX, voice_row_digest
    ledger_path = Path(ledger_path).resolve()
    evidence_root = (ROOT/'validation/artifacts' if ledger_path == Path(DEFAULT_LEDGER).resolve()
                     else ledger_path.parent).resolve()
    def require(ok):
        if not ok: raise ValueError('invalid_404_review')
    def unique(pairs):
        result = {}
        for key,value in pairs:
            require(key not in result);result[key]=value
        return result
    def read(path, maximum=256*1024):
        with Path(path).open('rb') as stream: data=stream.read(maximum+1)
        require(len(data)<=maximum)
        return data
    def artifact(reference, *, raw=False):
        path=Path(reference['path']).resolve()
        require(path.is_relative_to(evidence_root))
        data=read(path,2*1024*1024 if raw else 256*1024)
        require(sha256(data).hexdigest()==reference['sha256'])
        return data if raw else json.loads(data,object_pairs_hook=unique)
    try:
        require(re.fullmatch('[0-9a-f]{32}',row['id']) and row['charge_micro'] is None)
        review=json.loads(read(ledger_path.parent/'voice-cloud-reviews'/(row['id']+'.json')),object_pairs_hook=unique)
        require(type(review.get('schema')) is int and review['schema']==2
            and review.get('authorization')=='user_authorized_fresh_aliyun_task_only'
            and review.get('reservation_id')==row['id']
            and review.get('row_sha256')==voice_row_digest(row)
            and review.get('blocked_request_hash')==row['request_hash'])
        receipt,intent=artifact(review['receipt']),artifact(review['intent'])
        call=receipt['call']
        require(receipt.get('state')=='failed' and receipt.get('error_code')=='clone_api_http_failed'
            and call.get('http_status')==404 and call.get('provider')=='aliyun'
            and call.get('model')==OLD_MODEL and call.get('state')=='pending'
            and call.get('reservation_id')==row['id'] and call.get('reserved_micro')==row['reserved_micro'])
        require(intent.get('target_model')==OLD_MODEL and intent.get('text')==receipt.get('text')
            and type(intent.get('voice')) is str and intent['voice'].startswith('qwen-tts-vc-')
            and intent.get('no_retry') is True)
        body={'model':OLD_MODEL,'input':{'text':intent['text'],'voice':intent['voice'],'language_type':'Chinese'}}
        encoded=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        require(row['request_hash']==PREFIX+'tts:'+sha256(encoded).hexdigest()
            and row['reserved_micro']==len(intent['text'].encode('utf-8'))*100)
        legacy=artifact(review['legacy_source'],raw=True)
        require(sha256(legacy).hexdigest()==LEGACY_SOURCE_SHA256)
        authority=artifact(review['user_authorization'])
        require(type(authority.get('schema')) is int and authority['schema']==1
            and authority.get('authorized') is True and authority.get('purpose')=='test_input_only'
            and authority.get('allow_fresh_tasks') is True and authority.get('retain_original_hold') is True
            and authority.get('replay_original') is False
            and authority.get('reservation_id')==row['id']
            and authority.get('target_model')==NEW_MODEL and authority.get('reply_provider')=='doubao'
            and authority.get('user_answer')=='保留旧记录，核验后开新任务继续（推荐）')
        notice=artifact(review['retirement_notice'])
        require(notice.get('http_status')==200 and notice.get('url')==NOTICE and notice.get('retired_model')==OLD_MODEL)
        html=artifact(review['retirement_body'],raw=True)
        require(sha256(html).hexdigest()==notice['body_sha256']
            and OLD_MODEL.encode() in html and b'October 10, 2026' in html)
        return True
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return False
