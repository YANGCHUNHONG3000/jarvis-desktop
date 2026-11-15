import json
from pathlib import Path
from copy import deepcopy
import pytest
from agent_service import dsh_trial as trial


def test_claim_ignores_renaming_acceptance_and_output():
    original = {'name': 'one', 'acceptance': 'first', 'instruction': 'observe',
                'windows': [{'hwnd': 1}], 'scope': {'states': ['selected']}}
    renamed = {**deepcopy(original), 'name': 'renamed', 'acceptance': 'different prose'}
    assert trial.claim_key(original, 'dsh') == trial.claim_key(renamed, 'dsh')
    assert trial.claim_key(original, 'dsh') != trial.claim_key(original, 'baseline')


def test_metrics_preserves_unsettled_null_and_paid_unknown(tmp_path):
    root = tmp_path / 'model'
    first, second = root / 'call-01', root / 'call-02'
    first.mkdir(parents=True); second.mkdir()
    (first / 'unknown.json').write_text(json.dumps({'last_call': None}))
    (second / 'unknown.json').write_text(json.dumps({'last_call': {
        'state': 'settled', 'usage': {'prompt_tokens': 10, 'completion_tokens': 2,
        'total_tokens': 12}, 'charged_micro': 90, 'reservation_id': 'paid-unknown'}}))
    result = trial._metrics(tmp_path)
    assert result['unresolved_model_calls'] == 2
    assert result['settled_calls'] == 1
    assert result['total_tokens'] == 12
    assert result['charge_rmb'] == .00009


def test_inspect_never_starts_runtime_or_model(tmp_path, monkeypatch):
    payload = {'complete': False, 'upstream': {'status': 'completed'}}
    (tmp_path / 'result.json').write_text(json.dumps(payload))
    monkeypatch.setattr(trial, 'CloudClient', lambda **kw: pytest.fail('model invoked'))
    assert trial.inspect(tmp_path) == payload


def test_invalid_scope_refused_before_output(tmp_path):
    case = {'name': 'one', 'instruction': 'observe', 'windows': [],
            'scope': {}, 'acceptance': 'read only'}
    with pytest.raises(ValueError, match='scope_invalid'):
        trial.run(case, tmp_path / 'never', mode='dsh', approved_scope_sha256='wrong')
    assert not (tmp_path / 'never').exists()


def test_old_unknown_dialog_stays_blocked_under_new_window(tmp_path):
    from agent_service.computer import write_new
    claims, prior = tmp_path / 'claims', tmp_path / 'old'
    claims.mkdir(); prior.mkdir()
    native = prior / 'tasks' / 'one' / 'attempts' / '0001' / 'operations' / '0001'
    native.mkdir(parents=True)
    write_new(claims / 'old.json', {'output': str(prior)})
    write_new(prior / 'result.json', {'stage': {'task_root': str(prior / 'tasks' / 'one'),
        'summary': {'state': 'unknown', 'unsealed_effect': True}}})
    write_new(native / 'native-outcome.json', {'observation': {'window': {'hwnd': 11, 'pid': 12},
        'dialogs': [{'hwnd': 41, 'pid': 42}]}})
    resources, evidence = trial.protected_resources(claims)
    assert resources == [{'owner_hwnd': 41, 'owner_pid': 42}]
    assert len(evidence) == 2
    assert all(len(item['sha256']) == 64 for item in evidence)


def test_pending_prior_trial_cannot_be_bypassed(tmp_path):
    from agent_service.computer import write_new, ComputerError
    claims = tmp_path / 'claims'; claims.mkdir()
    write_new(claims / 'pending.json', {'output': str(tmp_path / 'unfinished')})
    with pytest.raises(ComputerError, match='prior_run_unresolved'):
        trial.protected_resources(claims)


def test_unknown_without_native_evidence_blocks_old_window(tmp_path):
    from agent_service.computer import write_new
    claims, prior = tmp_path / 'claims', tmp_path / 'old'
    claims.mkdir(); prior.mkdir()
    write_new(claims / 'old.json', {'output': str(prior)})
    write_new(prior / 'result.json', {'stage': {'summary': {'state': 'unknown'}}})
    write_new(prior / 'case.json', {'windows': [{'hwnd': 11, 'pid': 12}]})
    resources, _ = trial.protected_resources(claims)
    assert resources == [{'owner_hwnd': 11, 'owner_pid': 12}]


def test_missing_inspection_evidence_is_not_no_effect(tmp_path):
    from agent_service.computer import write_new, ComputerError
    claims, prior = tmp_path / 'claims', tmp_path / 'old'
    claims.mkdir(); prior.mkdir()
    write_new(claims / 'old.json', {'output': str(prior)})
    write_new(prior / 'result.json', {'status': 'stopped',
        'inspect_error': 'dsh_trial_evidence_inspection_failed'})
    with pytest.raises(ComputerError, match='prior_evidence_invalid'):
        trial.protected_resources(claims)


def test_direct_runner_pins_new_contract_without_legacy_scheduler(tmp_path, monkeypatch):
    from agent_service import dsh_direct, dsh_desktop, dsh_runtime, windows_access, windows_stages
    from agent_service.computer import digest
    monkeypatch.setattr(trial, '__file__', str(tmp_path / 'repo' / 'agent_service' / 'dsh_trial.py'))
    monkeypatch.setattr(trial, 'model_identity', lambda: {'model': 'offline-test'})
    monkeypatch.setattr(trial, 'DSHModel', lambda *a, **k: type('NoModel', (), {
        'complete': lambda *a: pytest.fail('unexpected model call')})())
    monkeypatch.setattr(dsh_runtime, 'runtime_spec', lambda: object())
    class Backend:
        def __init__(self, **kwargs): pass
        def end_run(self): pass
    monkeypatch.setattr(windows_access, 'AutoWindowsBackend', Backend)
    for name in ('create', 'advance', 'execute'):
        monkeypatch.setattr(windows_stages, name, lambda *a, **k: pytest.fail('legacy scheduling invoked'))
    monkeypatch.setattr(dsh_desktop, 'DesktopSession', lambda *a, **k: pytest.fail('legacy session constructed'))
    called=[]
    class Direct:
        def __init__(self, *a, **k): called.append('direct')
        def tool_handler(self, payload): pytest.fail('unexpected desktop call')
        def inspect(self): return {'stage': {'completed_stages': []}, 'metrics': {'actions': 0}}
    monkeypatch.setattr(dsh_direct, 'DirectDesktopSession', Direct)
    class Runtime:
        def __init__(self, spec): pass
        def run(self, init, *a, **kw):
            assert init['tool_specs'] == dsh_direct.DIRECT_TOOL_SPECS
            assert init['task'] == case['instruction']
            assert 'direct route supports only listed ordinary' in init['system']
            return {'status': 'completed', 'model_calls': 0, 'tool_calls': 0}
    monkeypatch.setattr(dsh_runtime, 'DSHProcess', Runtime)
    scope={'schema':1, 'instruction':'select a file', 'windows':[{'hwnd':1}], 'states':['selected']}
    case={'name':'direct', 'instruction':scope['instruction'], 'windows':scope['windows'],
          'scope':scope, 'acceptance':'independent verification required'}
    output=tmp_path/'result'
    result=trial.run(case,output,mode='dsh-direct',approved_scope_sha256=digest(scope))
    assert called==['direct'] and result['complete'] is False
    assert json.loads((output/'started.json').read_text('utf-8'))['execution_contract']=='direct-windows-task-v1'
    assert trial.claim_key(case,'dsh-direct') != trial.claim_key(case,'dsh')


def test_direct_inspect_rechecks_evidence_without_model_or_backend(tmp_path, monkeypatch):
    from agent_service import dsh_direct
    from agent_service.computer import write_new
    write_new(tmp_path/'result.json',{'mode':'dsh-direct','desktop':{'untrusted':'old summary'}})
    write_new(tmp_path/'case.json',{'instruction':'select file','windows':[{'hwnd':1}]})
    write_new(tmp_path/'resource-guard.json',{'scope':{'states':['selected']}})
    monkeypatch.setattr(trial,'CloudClient',lambda **k:pytest.fail('unexpected model'))
    class ReadOnly:
        def __init__(self,root,instruction,windows,*,scope):
            assert root == tmp_path/'desktop'
        def inspect(self): return {'reopened_read_only':True,'verified_by_fixture':True}
    monkeypatch.setattr(dsh_direct,'DirectDesktopSession',ReadOnly)
    result=trial.inspect(tmp_path)
    assert result['desktop']['reopened_read_only'] is True
    assert result['inspection']=='stored_child_evidence_verified_no_live_observation'
