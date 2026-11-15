"""Interaction opt-in travels only with a current, claimed native task."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

import pytest

from agent_service import dsh_native_scope as cap, dsh_native_tasks as tasks
from agent_service.computer import digest
from run_jarvis_native_dsh import load_web_scope


@pytest.fixture
def approved(tmp_path, monkeypatch):
    edge = tmp_path/'msedge.exe'; edge.write_bytes(b'edge identity fixture')
    monkeypatch.setattr(cap, '_edge', lambda: cap._file(edge))
    task = 'Search https://www.python.org/ for getting started and save a summary.'
    scope = cap.prepare_scope(task, 'https://www.python.org/', web_interaction=True)
    return task, scope, tasks.NativeTaskStore(tmp_path/'tasks')


def test_new_task_freezes_explicit_capability_and_preserves_old_readonly(approved):
    task, scope, store = approved
    record = store.prepare(task, scope=scope)
    assert scope['schema'] == 2 and scope['web_interaction'] is True
    assert scope['web_policy_version'] == 4
    assert (record['budget_version'],record['max_calls'],record['seconds']) == (3,20,480)
    assert store._submission(record['id']) == record
    p=Path(record['task_file']); assert '允许站内GET搜索' in p.read_text(encoding='utf-8')
    old=cap.prepare_scope(task, 'https://www.python.org/')
    assert old['schema'] == 1 and 'web_interaction' not in old
    oldrecord=store.prepare(task, scope=old)
    assert '仅HTTPS只读浏览' in Path(oldrecord['task_file']).read_text(encoding='utf-8')
    assert (oldrecord['max_calls'],oldrecord['seconds']) == (12,360)


def test_original_interaction_scope_without_policy_field_remains_readable(approved):
    task,scope,store=approved
    scope.pop('web_policy_version')
    scope['sha256']=digest({k:v for k,v in scope.items() if k!='sha256'})
    assert cap.validate_scope(scope,task)==scope
    record=store.prepare(task,scope=scope)
    assert store._submission(record['id'])==record


@pytest.mark.parametrize('version',[2,3])
def test_earlier_scope_keeps_its_frozen_policy_version(approved,version):
    task,scope,store=approved
    scope['web_policy_version']=version
    scope['sha256']=digest({k:v for k,v in scope.items() if k!='sha256'})
    record=store.prepare(task,scope=scope)
    assert store._submission(record['id'])['capability_scope']['web_policy_version']==version


@pytest.mark.parametrize('change', ['flag','schema','task'])
def test_optin_tamper_rejected_even_with_rehashed_metadata(approved,change):
    task, scope, _ = approved
    wrong=deepcopy(scope)
    if change=='flag':wrong['web_interaction']=False
    if change=='schema':wrong['schema']=1
    if change=='task':wrong['task']='different task'
    wrong['sha256']=digest({k:v for k,v in wrong.items() if k!='sha256'})
    with pytest.raises(ValueError):cap.validate_scope(wrong,task)


def test_launch_requires_actual_claim_and_exact_task_scope(approved):
    task, scope, store=approved
    record=store.prepare(task,scope=scope);folder=store._folder(record['id'])
    prompt=Path(record['task_file']).read_text(encoding='utf-8')
    with pytest.raises(FileNotFoundError):
        load_web_scope(folder/'web-scope.json',prompt,folder/'run',scope['browser_hosts'])
    claim={'id':record['id'],'automatic_replay':False,'submission_sha256':sha256(tasks.encoded(record)).hexdigest()}
    (folder/'execution-claim.json').write_text(json.dumps(claim),encoding='utf-8')
    assert load_web_scope(folder/'web-scope.json',prompt,folder/'run',scope['browser_hosts'])==scope
    with pytest.raises(ValueError,match='owner_changed'):
        load_web_scope(folder/'web-scope.json',prompt,folder/'run',['docs.python.org'])


@pytest.mark.parametrize('field,value',[('max_calls',21),('seconds',481),('budget_version',1)])
def test_new_budget_binding_is_checked_before_dispatch(approved,field,value):
    task,scope,store=approved;r=store.prepare(task,scope=scope);r[field]=value
    path=store._folder(r['id'])/'submission.json';path.write_text(json.dumps(r),encoding='utf-8')
    with pytest.raises(ValueError,match='budget_binding'):
        store.execute(r['id'])
    assert not (path.parent/'execution-claim.json').exists()


def test_interaction_requires_sites_before_any_window_discovery(tmp_path,monkeypatch):
    monkeypatch.setattr(cap,'_windows',lambda *a:pytest.fail('no discovery before rejection'))
    with pytest.raises(ValueError,match='requires_sites_only'):
        cap.prepare_scope('Search getting started',web_interaction=True)
