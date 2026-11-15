"""Real isolated Mem0 components; no cloud API or physical audio streams.

The installation-dependent cases skip on machines without the optional worker.
Ordinary realtime hook tests remain in test_voice_realtime.py.
"""
import json
from pathlib import Path
import sqlite3

import pytest

from agent_service.voice_memory import VoiceMemory,memory_readiness

pytestmark=pytest.mark.skipif(not memory_readiness()['ready'],reason='Isolated voice memory runtime not installed')


def put(memory,identifier='turn-1',text='我喜欢喝不加糖的乌龙茶，我养的绿萝叫小满。',reply='我记住了。',status='completed'):
    memory.request('begin',turn_id=identifier,session_id='test-session',user_text=text)
    memory.request('reply',turn_id=identifier,assistant_text=reply,model_receipt={'state':'settled','fixture':True})
    memory.request('terminal',turn_id=identifier,status=status)


def test_separate_worker_restart_restores_exact_pair(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False);pid=m.process.pid
    put(m,reply='你喜欢无糖乌龙茶，绿萝叫小满。');m.close()
    again=VoiceMemory(tmp_path,import_legacy=False)
    try:
        assert again.process.pid!=pid and again.initial['stored_turns']==1
        assert again.initial['history']==[{'role':'user','content':'我喜欢喝不加糖的乌龙茶，我养的绿萝叫小满。'},
            {'role':'assistant','content':'你喜欢无糖乌龙茶，绿萝叫小满。'}]
        assert again.initial['index_pending']==0 and again.initial['cloud_calls']==0
    finally:again.close()


def test_semantic_paraphrase_recall_and_unrelated_query(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(m)
        assert '乌龙茶' in m.request('recall',query='我平时爱喝什么饮料')['retrieved'][0]['user']
        assert '小满' in m.request('recall',query='我的植物叫什么')['retrieved'][0]['user']
        assert m.request('recall',query='我的银行卡尾号是什么')['retrieved']==[]
        assert m.request('recall',query='今天北京天气怎么样')['retrieved']==[]
        assert m.request('recall',query='我的植物叫什么',exclude_ids=['turn-1'])['retrieved']==[]
    finally:m.close()


def test_idempotence_and_conflicts_do_not_rewrite_heard_reply(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(m);put(m)
        assert m.request('status')['stored_turns']==1
        with pytest.raises(ValueError,match='turn_conflict'):
            m.request('begin',turn_id='turn-1',session_id='test-session',user_text='不同原文')
        with pytest.raises(ValueError,match='reply_conflict'):
            m.request('reply',turn_id='turn-1',assistant_text='不同回复',model_receipt={'state':'settled'})
        with pytest.raises(ValueError,match='terminal_conflict'):
            m.request('terminal',turn_id='turn-1',status='failed')
        assert m.request('restore')['history'][-1]['content']=='我记住了。'
    finally:m.close()


def test_generated_but_not_played_and_pending_input_survive_process_kill(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False)
    m.request('begin',turn_id='unheard',session_id='a',user_text='我的绿萝叫小满。')
    m.request('reply',turn_id='unheard',assistant_text='已经记录这个名字。',model_receipt={'state':'settled'})
    m.request('begin',turn_id='pending',session_id='a',user_text='我喜欢乌龙茶。')
    m.process.kill();m.process.wait(5);m.close()
    again=VoiceMemory(tmp_path,import_legacy=False)
    try:
        assert again.initial['stored_turns']==2
        assert again.initial['turn_ids']==['unheard']
        assert '未完整播完' in again.initial['history'][-1]['content']
        assert again.request('status')['index_pending']==0
    finally:again.close()


def test_pending_model_receipt_is_not_saved_as_an_answer(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False)
    try:
        m.request('begin',turn_id='one',session_id='a',user_text='原话。')
        with pytest.raises(ValueError,match='reply_unverified'):
            m.request('reply',turn_id='one',assistant_text='未经核验的回答',model_receipt={'state':'pending'})
        assert m.request('restore')['history']==[]
    finally:m.close()


def test_namespace_isolation_and_exclusive_owner_lease(tmp_path):
    first=VoiceMemory(tmp_path/'one',import_legacy=False)
    try:
        put(first)
        with pytest.raises(ValueError,match='Timeout'):
            VoiceMemory(tmp_path/'one',import_legacy=False,timeout=15)
        other=VoiceMemory(tmp_path/'two',import_legacy=False)
        try:
            assert other.initial['stored_turns']==0
            assert other.request('recall',query='我的绿萝叫什么')['retrieved']==[]
        finally:other.close()
        assert first.request('status')['stored_turns']==1
    finally:first.close()


def test_index_repair_finds_existing_mem0_ids_instead_of_duplicating(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False);put(m);m.close()
    with sqlite3.connect(tmp_path/'transcripts.sqlite3') as db:
        old=db.execute('SELECT user_index_id FROM turns').fetchone()[0]
        db.execute('UPDATE turns SET user_index_id=NULL');db.commit()
    again=VoiceMemory(tmp_path,import_legacy=False)
    try:assert again.initial['index_pending']==0
    finally:again.close()
    with sqlite3.connect(tmp_path/'transcripts.sqlite3') as db:
        assert db.execute('SELECT user_index_id FROM turns').fetchone()[0]==old


def test_corrupt_journal_is_preserved_and_never_reset(tmp_path):
    path=tmp_path/'transcripts.sqlite3';original=b'corrupt fixture preserved';path.write_bytes(original)
    with pytest.raises(ValueError,match='DatabaseError'):VoiceMemory(tmp_path,import_legacy=False)
    assert path.read_bytes()==original


def test_recent_window_keeps_older_turn_semantically_available(tmp_path):
    m=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(m,identifier='old-fact',text='我喜欢不加糖的乌龙茶。')
        for index in range(25):put(m,identifier='later-'+str(index),text=f'隔离测试的中性对话编号{index}。')
        restored=m.request('restore')
        assert len(restored['turn_ids'])==24 and 'old-fact' not in restored['turn_ids']
        recalled=m.request('recall',query='我平时喜欢什么茶',exclude_ids=restored['turn_ids'])
        assert any(row['turn_id']=='old-fact' for row in recalled['retrieved'])
        assert m.request('status')['stored_turns']==26
    finally:m.close()


def test_proactive_assistant_persists_without_fabricating_a_user_turn(tmp_path):
    memory=VoiceMemory(tmp_path,import_legacy=False)
    memory.request('begin_proactive',turn_id='initiative-one',session_id='session',reason='用户说希望多陪伴',event_id='event-one')
    memory.request('reply',turn_id='initiative-one',assistant_text='如果现在有空，可以一起聊聊今天的小事。',model_receipt={'state':'settled','fixture':True})
    memory.request('terminal',turn_id='initiative-one',status='completed');memory.close()
    restored=VoiceMemory(tmp_path,import_legacy=False)
    try:
        assert restored.initial['history']==[{'role':'assistant','content':'（贾维斯主动联系）如果现在有空，可以一起聊聊今天的小事。'}]
        rows=restored.request('recall',query='聊聊今天的小事')['retrieved']
        assert rows[0]['source']=='proactive_assistant' and rows[0]['user']==''
        with sqlite3.connect(tmp_path/'transcripts.sqlite3') as db:
            assert db.execute('select user_text,source from turns').fetchone()==('','proactive_assistant')
    finally:restored.close()


def manage(memory,identifier,action,correction=None):
    item=next(r for r in memory.request('browse')['items'] if r['turn_id']==identifier)
    import uuid
    return memory.request('manage',turn_id=identifier,action=action,correction=correction,
        expected_revision=item['revision'],original_sha256=item['original_sha256'],command_id=uuid.uuid4().hex)


def test_stopped_memory_survives_worker_restart_and_can_be_reactivated(tmp_path):
    memory=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(memory);manage(memory,'turn-1','exclude')
        assert memory.request('restore')['history']==[]
        assert memory.request('recall',query='我的绿萝叫什么')['retrieved']==[]
    finally:memory.close()
    again=VoiceMemory(tmp_path,import_legacy=False)
    try:
        assert not again.initial['history']
        assert again.request('browse')['items'][0]['action']=='exclude'
        manage(again,'turn-1','original')
        assert again.request('restore')['history']
        assert again.request('recall',query='我的绿萝叫什么')['retrieved'][0]['user'].endswith('小满。')
    finally:again.close()


def test_correction_is_independently_indexed_user_source_with_immutable_transcript(tmp_path):
    memory=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(memory,text='我养的猫叫橘子。',reply='你的猫叫橘子。')
        original=memory.request('export')['records']
        correction='我现在养的是一只狗，名字叫饼干。'
        result=manage(memory,'turn-1','correct',correction)
        assert result['correction_index_pending']==0 and not result['index_errors']
        assert memory.request('restore')['history']==[{'role':'user','content':correction}]
        recall=memory.request('recall',query='我的狗叫什么名字')['retrieved']
        assert recall and recall[0]['user']==correction and recall[0]['source']=='user_memory_correction'
        assert all(not r['assistant'] for r in recall)
        assert memory.request('export')['records']==original
    finally:memory.close()
    again=VoiceMemory(tmp_path,import_legacy=False)
    try:
        assert again.initial['history']==[{'role':'user','content':correction}]
        assert again.request('recall',query='我的宠物叫什么')['retrieved'][0]['user']==correction
        assert len(again.request('export')['changes'])==1
    finally:again.close()


def test_stopping_one_record_does_not_falsely_promise_all_duplicate_mentions_forgotten(tmp_path):
    memory=VoiceMemory(tmp_path,import_legacy=False)
    try:
        put(memory,'one',text='我喜欢无糖乌龙茶。');put(memory,'two',text='我的饮料偏好是无糖乌龙茶。')
        assert len(memory.request('browse',query='乌龙茶')['items'])==2
        manage(memory,'one','exclude')
        recall=memory.request('recall',query='我喜欢喝什么茶')['retrieved']
        assert {r['turn_id'] for r in recall}=={'two'}
        manage(memory,'two','exclude')
        assert not memory.request('recall',query='我喜欢喝什么茶')['retrieved']
        assert not memory.request('restore')['history']
    finally:memory.close()
