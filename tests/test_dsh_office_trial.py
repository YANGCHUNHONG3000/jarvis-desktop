"""Mixed DSH registration, authorization and no fallback; no cloud or UI."""
from copy import deepcopy
import json
import pytest

from agent_service import dsh_trial as trial
from agent_service.computer import ComputerError, digest, write_new


def case():
    scope = {'schema': 1, 'instruction': 'edit approved copies then select a file',
             'windows': [{'hwnd': 1}], 'states': ['selected']}
    return {'name': 'office-test', 'instruction': scope['instruction'], 'windows': scope['windows'],
            'scope': scope, 'acceptance': 'independent', 'office': {
                'records': [{'path': 'C:/example.xlsx', 'sha256': 'a' * 64}],
                'scope': [{'source_id': 'e1', 'locations': [
                    {'at': {'sheet': 'Data', 'cell': 'B2'}, 'allowed_after': [8]}]}],
                'max_batches': 2}}


@pytest.mark.parametrize('part', ['file', 'hash', 'position', 'value', 'batches'])
def test_office_authority_and_claim_bind_every_scope_dimension(part):
    original, changed = case(), case()
    office = changed['office']
    if part == 'file': office['records'][0]['path'] = 'C:/other.xlsx'
    if part == 'hash': office['records'][0]['sha256'] = 'b' * 64
    if part == 'position': office['scope'][0]['locations'][0]['at']['cell'] = 'C2'
    if part == 'value': office['scope'][0]['locations'][0]['allowed_after'] = [9]
    if part == 'batches': office['max_batches'] = 3
    assert digest(trial.approval_scope(original, 'dsh-office')) != digest(trial.approval_scope(changed, 'dsh-office'))
    assert trial.claim_key(original, 'dsh-office') != trial.claim_key(changed, 'dsh-office')
    relabelled = deepcopy(original)
    relabelled.update(name='another-label', acceptance='another-description')
    assert trial.claim_key(original, 'dsh-office') == trial.claim_key(relabelled, 'dsh-office')


def test_windows_only_approval_cannot_authorize_office(tmp_path):
    request = case()
    with pytest.raises(ComputerError, match='scope_invalid'):
        trial.run(request, tmp_path / 'out', mode='dsh-office',
                  approved_scope_sha256=digest(request['scope']))
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('office,issue,code', [
    ({'blocked_unknown': True}, None, 'prior_office_unknown_no_replay'),
    ({'blocked_unknown': False}, 'inspection_failed', 'prior_office_evidence_invalid'),
    ({'blocked_unknown': 'false'}, None, 'prior_office_evidence_invalid'),
])
def test_prior_office_unknown_or_missing_proof_blocks_new_trial(tmp_path, office, issue, code):
    prior, claims = tmp_path / 'prior', tmp_path / 'claims'
    prior.mkdir(); claims.mkdir()
    write_new(claims / 'old.json', {'output': str(prior)})
    write_new(prior / 'result.json', {'office': office, 'office_inspect_error': issue,
        'desktop': {'stage': {'summary': {'state': 'verified'}}}})
    with pytest.raises(ComputerError, match=code):
        trial.protected_resources(claims)


def test_prior_office_known_none_does_not_create_unknown(tmp_path):
    prior, claims = tmp_path / 'prior', tmp_path / 'claims'
    prior.mkdir(); claims.mkdir()
    write_new(claims / 'old.json', {'output': str(prior)})
    write_new(prior / 'result.json', {'office': {'blocked_unknown': False},
        'desktop': {'stage': {'summary': None}}})
    assert trial.protected_resources(claims) == ([], [])


def test_single_actual_upstream_loop_selects_office_then_desktop_and_stops_on_unknown(tmp_path):
    from agent_service.dsh_runtime import DSHProcess, runtime_spec
    class Session:
        def __init__(self, unknown=False): self.calls, self.unknown = [], unknown
        def tool_handler(self, payload):
            self.calls.append(payload)
            if self.unknown: raise ComputerError('office_unknown_no_replay')
            return {'state': 'verified', 'effects': 'verified', 'records': []}
    definitions = [{'name': name, 'description': name, 'parameters': {
        'type': 'object', 'properties': {}, 'additionalProperties': False}}
        for name in ['office_edit', 'desktop_observe']]
    init = {'task': 'edit then observe', 'system': 'Use tools', 'model': 'offline-fake',
            'max_steps': 4, 'tool_specs': definitions}
    for unknown in (False, True):
        desktop, office, model_calls = Session(), Session(unknown), []
        def model(payload):
            model_calls.append(payload)
            n = len(model_calls)
            if n <= 2:
                return {'turn': {'type': 'tool_call', 'id': f'call-{n}',
                    'name': 'office_edit' if n == 1 else 'desktop_observe', 'arguments': {}}}
            return {'turn': {'type': 'text', 'text': 'Done'}}
        runtime = DSHProcess(runtime_spec())
        if unknown:
            with pytest.raises(ComputerError, match='unknown_no_replay'):
                runtime.run(init, model, trial._tool_router(desktop, office), timeout_seconds=15)
            assert len(model_calls) == 1 and desktop.calls == []
        else:
            result = runtime.run(init, model, trial._tool_router(desktop, office), timeout_seconds=15)
            assert result['tool_calls'] == 2 and len(model_calls) == 3
            assert len(desktop.calls) == len(office.calls) == 1


def test_office_inspect_rechecks_both_sessions_without_running(tmp_path, monkeypatch):
    from agent_service import dsh_direct
    request = case()
    write_new(tmp_path / 'result.json', {'mode': 'dsh-office', 'complete': False})
    write_new(tmp_path / 'case.json', request)
    write_new(tmp_path / 'resource-guard.json', {'scope': request['scope']})
    (tmp_path / 'office').mkdir()
    write_new(tmp_path / 'office/session.json', {})
    calls = []
    class Stored:
        def __init__(self, *a, **k): pass
        def inspect(self): return {'read_only': True}
    monkeypatch.setattr(dsh_direct, 'DirectDesktopSession', Stored)
    def office(root, supplied):
        calls.append(supplied)
        return Stored()
    monkeypatch.setattr(trial, '_office_session', office)
    result = trial.inspect(tmp_path)
    assert result['desktop']['read_only'] and result['office']['read_only'] and calls == [request]
