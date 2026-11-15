"""Offline workbench orchestration only; fake native fixtures are not real acceptance."""
from copy import deepcopy
from pathlib import Path
import pytest
from agent_service import openmaus_workbench as wb, openmaus_reconcile as reconcile
from agent_service import openmaus_dispatch as dispatch, adapter_development as dev
from test_openmaus_dispatch import prepared, returned_fixture
from test_openmaus_handoff import ready


@pytest.fixture(autouse=True)
def offline_reconcile(monkeypatch):
    monkeypatch.setattr(reconcile, 'inspect_original', lambda *_a, **_k: {
        'state': 'reconciled_completed', 'reason': 'offline fixture only', 'can_dispatch': False})


def context(p):
    entry=wb._entry(p.task,p.root)
    return entry, p.base,p.store,p.root.parent


def test_prepared_job_read_has_no_dispatch(prepared, monkeypatch):
    monkeypatch.setattr(dispatch,'dispatch',lambda *_a,**_k: pytest.fail('read dispatched'))
    v=wb.inspect_entry(*context(prepared))
    assert v['actions']==['dispatch'] and v['state']=='queued'
    assert not (prepared.root/'dispatch-intent.json').exists()


def test_gap_with_existing_claim_cannot_dispatch_again(prepared):
    v=wb.inspect_entry(wb._entry(prepared.task),prepared.base,prepared.store,prepared.root.parent)
    assert v['actions']==[] and v['state']=='blocked'


def test_completed_unadmitted_candidate_can_only_import_or_read(prepared):
    returned_fixture(prepared)
    v=wb.inspect_entry(*context(prepared))
    assert set(v['actions'])=={'admit','reconcile'}
    assert v['candidate']['test_plan'] and v['proposal'] is None


def test_completed_reviewed_candidate_reuses_gates(ready,monkeypatch):
    p=ready.p
    monkeypatch.setattr(dev,'_gate',lambda *_a: {'passed':True,'offline_fixture':True})
    monkeypatch.setattr(dev,'test',lambda *_a,**_k: pytest.fail('repeated test'))
    v=wb.inspect_entry(*context(p))
    assert v['proposal']['stages']['activation']
    assert 'handoff' in v['actions'] and 'test' not in v['actions'] and 'dispatch' not in v['actions']


def test_stale_token_rejects_before_any_action(prepared):
    with pytest.raises(wb.WorkbenchError,match='preview_changed'):
        wb.execute(context(prepared)[0],'dispatch','stale',*context(prepared)[1:])
    assert not (prepared.root/'gateway').exists()


def test_admit_uses_existing_return_and_does_not_dispatch(prepared,monkeypatch):
    returned_fixture(prepared)
    monkeypatch.setattr(dispatch,'dispatch',lambda *_a,**_k: pytest.fail('duplicate send'))
    entry,base,store,jobs=context(prepared);v=wb.inspect_entry(entry,base,store,jobs)
    updated=wb.execute(entry,'admit',v['token'],base,store,jobs)
    assert updated['proposal'] and 'test' in updated['actions']
    assert 'admit' not in updated['actions']


@pytest.mark.parametrize('state',['blocked','reconciled_failed'])
def test_readonly_failure_blocks_mutating_stages(ready,monkeypatch,state):
    p=ready.p
    monkeypatch.setattr(reconcile,'inspect_original',lambda *_a,**_k: {'state':state,'reason':'test blocked','can_dispatch':False})
    v=wb.inspect_entry(*context(p))
    assert v['actions']==['reconcile']
    with pytest.raises(wb.WorkbenchError,match='action_not_available'):
        wb.execute(context(p)[0],'handoff',v['token'],*context(p)[1:])


def test_handoff_returns_verified_batch_without_workspace_mutation(ready,monkeypatch):
    monkeypatch.setattr(dev,"_gate",lambda *_a: {"passed":True,"offline_fixture":True})
    p=ready.p;entry,base,store,jobs=context(p);v=wb.inspect_entry(entry,base,store,jobs)
    before={f: f.read_bytes() for f in ready.workspace.rglob('*') if f.is_file()}
    out=wb.execute(entry,'handoff',v['token'],base,store,jobs)
    assert out['handoff_records']==[{'path':a['path'],'sha256':a['sha256']} for a in ready.artifacts]
    assert all(f.read_bytes()==raw for f,raw in before.items())


def test_token_stable_between_reads_and_changes_with_stage(prepared):
    returned_fixture(prepared);args=context(prepared)
    first=wb.inspect_entry(*args);assert first['token']==wb.inspect_entry(*args)['token']
    wb.execute(args[0],'admit',first['token'],*args[1:])
    assert first['token']!=wb.inspect_entry(*args)['token']


def test_out_of_scope_job_rejected(prepared):
    v=wb.inspect_entry(wb._entry(prepared.task,prepared.root),prepared.base,prepared.store,prepared.root/'elsewhere')
    assert v['state']=='blocked' and v['actions']==[]


def test_reconcile_has_no_model_or_dispatch(prepared,monkeypatch):
    returned_fixture(prepared);entry,base,store,jobs=context(prepared)
    monkeypatch.setattr(dispatch,'dispatch',lambda *_a,**_k: pytest.fail('dispatched'))
    v=wb.inspect_entry(entry,base,store,jobs)
    out=wb.execute(entry,'reconcile',v['token'],base,store,jobs)
    assert out['reconciliation']['can_dispatch'] is False


def test_changed_reconciliation_proof_invalidates_old_approval(prepared,monkeypatch):
    returned_fixture(prepared)
    proof={'state':'reconciled_completed','reason':'offline fixture','files_sha256':'a'*64}
    monkeypatch.setattr(reconcile,'inspect_original',lambda *_a,**_k:deepcopy(proof))
    args=context(prepared);view=wb.inspect_entry(*args)
    proof['files_sha256']='b'*64
    with pytest.raises(wb.WorkbenchError,match='preview_changed'):
        wb.execute(args[0],'admit',view['token'],*args[1:])
    assert not (prepared.root/'admitted.json').exists()
