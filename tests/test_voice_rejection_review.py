"""Fresh task authority after the retained legacy Aliyun 404; no paid calls."""
from hashlib import sha256
import json
import sqlite3

import pytest

from agent_service import voice_cloud as vc, voice_rejection_review as review_module


@pytest.fixture
def case(tmp_path,monkeypatch):
    ledger=vc.VoiceLedger('tts',path=tmp_path/'ledger.db')
    intent=dict(target_model=review_module.OLD_MODEL,text='测试旧请求。',voice='qwen-tts-vc-owner',no_retry=True)
    body={'model':intent['target_model'],'input':{'text':intent['text'],'voice':intent['voice'],'language_type':'Chinese'}}
    request=sha256(json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    amount=len(intent['text'].encode())*100
    rid=ledger.reserve(amount,request)
    with sqlite3.connect(ledger.path) as db:
        db.row_factory=sqlite3.Row;row=dict(db.execute('SELECT * FROM reservations WHERE id=?',(rid,)).fetchone())
    def artifact(name,value,raw=False):
        path=tmp_path/name;path.write_bytes(value if raw else json.dumps(value,ensure_ascii=False).encode())
        return dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest())
    source=b'fixed legacy fixture'
    monkeypatch.setattr(review_module,'LEGACY_SOURCE_SHA256',sha256(source).hexdigest())
    html=(review_module.OLD_MODEL+' October 10, 2026').encode()
    authority=dict(schema=1,authorized=True,purpose='test_input_only',allow_fresh_tasks=True,
        retain_original_hold=True,replay_original=False,reservation_id=rid,target_model=review_module.NEW_MODEL,
        reply_provider='doubao',user_answer='保留旧记录，核验后开新任务继续（推荐）')
    receipt=dict(state='failed',error_code='clone_api_http_failed',text=intent['text'],
        call=dict(http_status=404,provider='aliyun',model=review_module.OLD_MODEL,state='pending',
            reservation_id=rid,reserved_micro=amount))
    review=dict(schema=2,authorization='user_authorized_fresh_aliyun_task_only',reservation_id=rid,
        row_sha256=vc.voice_row_digest(row),blocked_request_hash=row['request_hash'],
        receipt=artifact('receipt.json',receipt),intent=artifact('intent.json',intent),
        legacy_source=artifact('source.py',source,True),user_authorization=artifact('authorization.json',authority),
        retirement_notice=artifact('notice.json',dict(http_status=200,url=review_module.NOTICE,
            retired_model=review_module.OLD_MODEL,body_sha256=sha256(html).hexdigest())),
        retirement_body=artifact('notice.html',html,True))
    folder=tmp_path/'voice-cloud-reviews';folder.mkdir()
    path=folder/(rid+'.json')
    def save():path.write_text(json.dumps(review,ensure_ascii=False),encoding='utf-8')
    save()
    return ledger,row,review,path,artifact,save


def test_review_retains_exact_old_row_and_allows_only_a_fresh_request(case):
    ledger,row,_,_,_,_=case
    assert vc.pending_voice_reservations(ledger.path)==[]
    assert vc.pending_voice_reservations(ledger.path,include_reviewed=True)==[row['id']]
    with vc.paid_voice_scope(ledger):
        with pytest.raises(ValueError,match='original_request_not_replayable'):
            ledger.reserve(row['reserved_micro'],row['request_hash'].split(':')[-1])
        new=ledger.reserve(10,'new-supported-model-request');ledger.settle(new,1,{'new':True})
    with sqlite3.connect(ledger.path) as db:
        db.row_factory=sqlite3.Row
        assert dict(db.execute('SELECT * FROM reservations WHERE id=?',(row['id'],)).fetchone())==row


def test_unrelated_unknown_blocks_even_with_valid_user_review(case):
    ledger,row,*_=case
    other=ledger.reserve(10,'different-unknown')
    assert vc.pending_voice_reservations(ledger.path)==[other]
    with pytest.raises(ValueError,match='prior_effect_unknown'):
        with vc.paid_voice_scope(ledger):pytest.fail('unknown bypass')


@pytest.mark.parametrize('change',[{'authorized':False},{'schema':True},{'allow_fresh_tasks':False},
    {'retain_original_hold':False},{'replay_original':True},{'reply_provider':'another'},
    {'target_model':review_module.OLD_MODEL},{'user_answer':'automatic continuation'}])
def test_authority_must_bind_exact_user_choice_and_retained_hold(case,change):
    ledger,row,review,_,artifact,save=case
    old=json.loads(open(review['user_authorization']['path'],encoding='utf-8').read())
    review['user_authorization']=artifact('authorization.json',{**old,**change});save()
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]


@pytest.mark.parametrize('change',[{'http_status':500},{'provider':'other'},{'model':'current-model'},
    {'reservation_id':'different'},{'reserved_micro':1},{'state':'settled'}])
def test_only_the_original_legacy_404_receipt_is_eligible(case,change):
    ledger,row,review,_,artifact,save=case
    old=json.loads(open(review['receipt']['path'],encoding='utf-8').read());old['call'].update(change)
    review['receipt']=artifact('receipt.json',old);save()
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]


def test_altered_intent_cannot_match_a_different_reserved_request(case):
    ledger,row,review,_,artifact,save=case
    old=json.loads(open(review['intent']['path'],encoding='utf-8').read());old['text']='不同文本。'
    review['intent']=artifact('intent.json',old);save()
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]


@pytest.mark.parametrize('part',['retirement_body','legacy_source','user_authorization'])
def test_mutated_evidence_restores_block(case,part):
    ledger,row,review,_,_,_=case
    with open(review[part]['path'],'ab') as stream:stream.write(b' changed')
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]


def test_duplicate_fields_or_removed_review_restore_block(case):
    ledger,row,_,path,_,_=case
    path.write_text('{"schema":2,"schema":2}')
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]
    path.unlink()
    assert vc.pending_voice_reservations(ledger.path)==[row['id']]
