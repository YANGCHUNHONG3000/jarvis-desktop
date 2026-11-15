import json
import sqlite3

import pytest

from agent_service.voice_memory_policy import MemoryPolicy,filter_profile_sources,sync_initiative_memory


@pytest.fixture
def policy(tmp_path):
    db=sqlite3.connect(tmp_path/'transcripts.sqlite3');db.row_factory=sqlite3.Row
    db.execute('''CREATE TABLE turns(seq INTEGER PRIMARY KEY,turn_id TEXT,session_id TEXT,user_text TEXT,
        assistant_text TEXT,created_at TEXT,status TEXT,source TEXT,source_ref TEXT,model_receipt TEXT)''')
    for i in range(1,4):
        db.execute('INSERT INTO turns VALUES(?,?,?,?,?,?,?,?,?,?)',
            (i,str(i),'s',f'我喜欢茶{i}。','记下了。','2026-11-13T12:00:00+00:00','completed','voice','ref','{"state":"settled"}'))
    db.commit();value=MemoryPolicy(db)
    yield value
    db.close()


def change(policy,identifier='1',action='exclude',**kwargs):
    item=next(x for x in policy.browse()['items'] if x['turn_id']==identifier)
    args=dict(turn_id=identifier,action=action,expected_revision=item['revision'],
              original_sha256=item['original_sha256'],command_id='cmd-'+identifier+'-'+str(item['revision']))
    args.update(kwargs);return policy.change(**args)


def test_projection_excludes_and_corrects_without_rewriting_originals(policy):
    original=[tuple(r) for r in policy.db.execute('SELECT * FROM turns')]
    change(policy);change(policy,'2','correct',correction='我现在喜欢咖啡。')
    views=policy.views()
    assert policy.project(policy.db.execute("SELECT * FROM turns WHERE turn_id='1'").fetchone(),views) is None
    projected=policy.project(policy.db.execute("SELECT * FROM turns WHERE turn_id='2'").fetchone(),views)
    assert projected['user_text']=='我现在喜欢咖啡。' and projected['assistant_text'] is None
    assert projected['source']=='user_memory_correction'
    assert [tuple(r) for r in policy.db.execute('SELECT * FROM turns')]==original
    change(policy,'1','original')
    assert policy.project(policy.db.execute("SELECT * FROM turns WHERE turn_id='1'").fetchone())['user_text']=='我喜欢茶1。'
    assert len(policy.export()['changes'])==3


def test_search_original_and_correction_literal_and_paginate(policy):
    change(policy,'2','correct',correction='现在喜欢咖啡。')
    assert [x['turn_id'] for x in policy.browse(query='咖啡')['items']]==['2']
    assert [x['turn_id'] for x in policy.browse(query='茶2')['items']]==['2']
    assert policy.browse(query='%')['items']==[]
    first=policy.browse(limit=2);second=policy.browse(limit=2,before=first['next_before'])
    assert [x['turn_id'] for x in first['items']+second['items']]==['3','2','1']
    assert second['next_before'] is None


def test_stale_revision_and_source_refused_atomically(policy):
    first=policy.browse()['items'][-1];change(policy)
    with pytest.raises(ValueError,match='revision_changed'):
        policy.change(turn_id='1',action='original',expected_revision=0,
            original_sha256=first['original_sha256'],command_id='stale')
    with pytest.raises(ValueError,match='source_changed'):
        policy.change(turn_id='2',action='exclude',expected_revision=0,original_sha256='bad',command_id='bad')
    assert len(policy.export()['changes'])==1


def test_exact_local_command_idempotence_and_conflicting_reuse(policy):
    first=policy.browse()['items'][-1]
    args=dict(turn_id='1',action='exclude',expected_revision=0,original_sha256=first['original_sha256'],command_id='same')
    assert not policy.change(**args)['existing']
    assert policy.change(**args)['existing']
    with pytest.raises(ValueError,match='id_conflict'):policy.change(**{**args,'action':'original'})
    assert len(policy.export()['changes'])==1


@pytest.mark.parametrize('action,correction',[('correct',' '),('exclude','意外正文'),('purge',None)])
def test_invalid_edits_cannot_delete_data(policy,action,correction):
    with pytest.raises(ValueError):change(policy,action=action,correction=correction)
    assert len(policy.export()['records'])==3 and not policy.export()['changes']


def test_corrupt_or_missing_management_never_reactivates_originals(policy):
    change(policy)
    policy.db.execute('DELETE FROM memory_views');policy.db.commit()
    with pytest.raises(ValueError,match='incomplete'):policy.views()
    with pytest.raises(ValueError,match='incomplete'):
        filter_profile_sources({'facts':{}},policy.db.execute('PRAGMA database_list').fetchone()[2].rsplit('transcripts.sqlite3',1)[0])


def test_changed_original_after_management_fails_closed(policy):
    change(policy)
    policy.db.execute("UPDATE turns SET user_text='来源已变化' WHERE turn_id='1'");policy.db.commit()
    with pytest.raises(ValueError,match='managed_source_changed'):
        policy.project(policy.db.execute("SELECT * FROM turns WHERE turn_id='1'").fetchone())


def test_profile_sources_and_derived_strategy_reconciled_without_erasing_quiet(policy,tmp_path):
    from agent_service.voice_initiative import InitiativeStore
    change(policy);change(policy,'2','correct',correction='新的事实。')
    store=InitiativeStore(tmp_path/'initiative.sqlite3')
    def seed(s):
        s.update(strategy='旧茶的主动话题',next_review_at='2026-11-30T12:00:00+08:00',quiet_until='resume',
            facts={'one':{'turn_id':'1'},'two':{'turn_id':'2'},'other':{'turn_id':'3'}})
    store.change('fixture',{},seed)
    sync_initiative_memory(store,tmp_path)
    state=store.read();before=json.dumps(state,sort_keys=True)
    assert state['quiet_until']=='resume' and state['review_hold'] and not state['strategy'] and state['next_review_at'] is None
    effective=filter_profile_sources(state,tmp_path)
    assert set(effective['facts'])=={'other'}
    assert len(store.read()['facts'])==3 # Original profile audit isn't erased.
    sync_initiative_memory(store,tmp_path)
    assert json.dumps(store.read(),sort_keys=True)==before


def test_archive_contains_raw_and_current_views_but_no_credential_files(policy,tmp_path):
    (tmp_path/'DEEPSEEK_API_KEY.txt').write_text('fixture-secret-not-readable')
    change(policy)
    archive=policy.export();encoded=json.dumps(archive,ensure_ascii=False)
    assert 'fixture-secret-not-readable' not in encoded and archive['physical_deletion'] is False
    assert len(archive['records'])==3 and archive['views'][0]['action']=='exclude'


def test_profile_read_uses_one_snapshot_when_edit_commits_between_queries(policy,tmp_path,monkeypatch):
    import threading
    from agent_service import voice_memory_policy as module
    policy.db.execute('PRAGMA journal_mode=WAL')
    change(policy)
    trigger=threading.Event();committed=threading.Event();errors=[]
    original_connect=sqlite3.connect
    def writer():
        try:
            assert trigger.wait(3)
            with original_connect(tmp_path/'transcripts.sqlite3') as db:
                db.row_factory=sqlite3.Row;p=MemoryPolicy(db)
                change(p,'1','original')
        except BaseException as exc:errors.append(exc)
        finally:committed.set()
    thread=threading.Thread(target=writer);thread.start()
    def read_connect(*args,**kwargs):
        db=original_connect(*args,**kwargs)
        def trace(sql):
            if sql.startswith('SELECT c.turn_id,c.command_id'):
                trigger.set();assert committed.wait(3)
        db.set_trace_callback(trace);return db
    monkeypatch.setattr(module.sqlite3,'connect',read_connect)
    state=filter_profile_sources({'facts':{'one':{'turn_id':'1'}}},tmp_path)
    thread.join(3)
    assert not errors and not thread.is_alive()
    assert state['facts']=={} # Reader finishes its old snapshot; next read sees activation.
    assert filter_profile_sources({'facts':{'one':{'turn_id':'1'}}},tmp_path)['facts']
