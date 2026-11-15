"""A reviewed 402 may allow a new task without clearing or replaying the old one."""
from hashlib import sha256
import json
import sqlite3

import pytest

from agent_service import voice_cloud as vc


@pytest.fixture
def review_case(tmp_path):
    db=tmp_path/'ledger.sqlite3';ledger=vc.VoiceLedger('llm',path=db)
    rid=ledger.reserve(13086,'old-request-hash')
    with sqlite3.connect(db) as connection:
        connection.row_factory=sqlite3.Row
        row=dict(connection.execute('SELECT * FROM reservations WHERE id=?',(rid,)).fetchone())
    def artifact(name,value):
        path=tmp_path/name;path.write_text(json.dumps(value),encoding='utf-8')
        return {'path':str(path),'sha256':sha256(path.read_bytes()).hexdigest()}
    receipt={'ok':False,'error':'model_http_402','model_call':{'reservation_id':rid,
        'provider':'deepseek','model':'deepseek-flash','state':'pending','reserved_micro':13086}}
    before={'http_status':200,'is_available':False,'balance_infos':[{'currency':'CNY','total_balance':'-0.02'}]}
    after={'http_status':200,'is_available':True,'balance_infos':[{'currency':'CNY','total_balance':'19.97'}]}
    review={'schema':1,'authorization':'user_authorized_fresh_task_only','reservation_id':rid,
        'row_sha256':vc.voice_row_digest(row),'blocked_request_hash':row['request_hash'],
        'receipt':artifact('receipt.json',receipt),'before_balance':artifact('before.json',before),
        'funded_balance':artifact('after.json',after)}
    folder=tmp_path/'voice-cloud-reviews';folder.mkdir();path=folder/(rid+'.json')
    path.write_text(json.dumps(review),encoding='utf-8')
    return db,ledger,row,review,path,artifact


def test_review_allows_fresh_task_while_retaining_old_row_and_hold(review_case):
    db,ledger,row,_,_,_=review_case
    assert vc.pending_voice_reservations(db)==[]
    assert vc.pending_voice_reservations(db,include_reviewed=True)==[row['id']]
    with vc.paid_voice_scope(ledger):
        pass
    assert ledger.snapshot()['held_micro']==13086
    with sqlite3.connect(db) as connection:
        connection.row_factory=sqlite3.Row
        assert dict(connection.execute('SELECT * FROM reservations WHERE id=?',(row['id'],)).fetchone())==row


def test_review_never_allows_original_request_hash_to_be_replayed(review_case):
    db,ledger,row,_,_,_=review_case
    with vc.paid_voice_scope(ledger):
        with pytest.raises(vc.VoiceCloudError,match='voice_original_request_not_replayable'):
            ledger.reserve(13086,'old-request-hash')
    assert ledger.snapshot()['held_micro']==13086


def test_unrelated_unknown_voice_call_still_blocks_all_dispatch(review_case):
    db,ledger,row,_,_,_=review_case
    other=vc.VoiceLedger('tts',path=db);rid=other.reserve(1000,'other-unknown')
    assert vc.pending_voice_reservations(db)==[rid]
    with pytest.raises(vc.VoiceCloudError,match='voice_prior_effect_unknown'):
        with vc.paid_voice_scope(ledger):pytest.fail('unknown bypassed')


@pytest.mark.parametrize('change',[
    {'schema':True},{'authorization':'auto-retry'},{'authorization':None},
    {'reservation_id':'other'},{'row_sha256':'bad'},{'blocked_request_hash':'different'},
])
def test_missing_or_mismatched_authority_cannot_bypass(review_case,change):
    db,_,row,review,path,_=review_case
    path.write_text(json.dumps({**review,**change}),encoding='utf-8')
    assert vc.pending_voice_reservations(db)==[row['id']]


@pytest.mark.parametrize('change',[
    {'error':'model_http_500'},{'ok':True},
    {'model_call':{'reservation_id':'wrong','provider':'deepseek','model':'deepseek-flash','state':'pending','reserved_micro':13086}},
])
def test_only_exact_preserved_deepseek_402_can_be_reviewed(review_case,change):
    db,_,row,review,path,artifact=review_case
    receipt=json.loads(open(review['receipt']['path'],encoding='utf-8').read())
    review['receipt']=artifact('receipt.json',{**receipt,**change})
    path.write_text(json.dumps(review),encoding='utf-8')
    assert vc.pending_voice_reservations(db)==[row['id']]


@pytest.mark.parametrize('balance',[
    {'http_status':402,'is_available':True,'balance_infos':[{'currency':'CNY','total_balance':'20'}]},
    {'http_status':200,'is_available':False,'balance_infos':[{'currency':'CNY','total_balance':'20'}]},
    {'http_status':200,'is_available':True,'balance_infos':[{'currency':'CNY','total_balance':'0'}]},
    {'http_status':200,'is_available':True,'balance_infos':[{'currency':'CNY','total_balance':'NaN'}]},
])
def test_unfunded_or_invalid_read_only_balance_keeps_block(review_case,balance):
    db,_,row,review,path,artifact=review_case
    review['funded_balance']=artifact('after.json',balance);path.write_text(json.dumps(review),encoding='utf-8')
    assert vc.pending_voice_reservations(db)==[row['id']]


def test_mutated_receipt_and_duplicate_review_fields_are_rejected(review_case):
    db,_,row,review,path,_=review_case
    receipt_path=review['receipt']['path']
    with open(receipt_path,'a',encoding='utf-8') as stream:stream.write(' ')
    assert vc.pending_voice_reservations(db)==[row['id']]
    path.write_text('{"schema":1,"schema":1}',encoding='utf-8')
    assert vc.pending_voice_reservations(db)==[row['id']]
