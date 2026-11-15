"""Isolated fixtures for saved-output recheck; not native qualification."""
from hashlib import sha256
from pathlib import Path
from shutil import copyfile

import pytest

from agent_service import office_action_batch as batch, office_action_native as native
from agent_service.computer import ComputerError, read_record, write_new
from test_office_action_preflight_recovery import failed, snapshot, setup


@pytest.fixture
def saved(failed, monkeypatch):
    from agent_service import office_action_recheck
    obj, backend, folder = failed
    request = folder / 'native-request.json'
    write_new(folder / 'native-intent.json', {'schema':1, 'request_sha256':sha256(request.read_bytes()).hexdigest(),
                                               'route':'wps_object_model_pywin32'})
    (folder / 'native-outcome.json').write_text('{"state":"unknown","code":"synthetic_failure"}', encoding='utf-8')
    # This injection tests orchestration only; real preservation is tested by native tests.
    monkeypatch.setattr(native, 'validate_result', lambda source, output, step: {'fixture':True})
    class FixtureVerifier:
        def __init__(self, *, pilot): assert pilot is False
        def verify(self, step, source, folder, receipt): return receipt['verification'].get('fixture') is True
    monkeypatch.setattr(office_action_recheck, 'NativeBackend', FixtureVerifier)
    return obj, backend, folder


class Readonly:
    def __init__(self): self.calls = []
    def execute(self, *args): pytest.fail('saved recheck must never execute a writer')
    def recheck(self, step, source, folder, prior, stop):
        self.calls.append((step, source, prior))
        output = folder / 'readonly-copy.xlsx'
        copyfile(prior / 'native-output.xlsx', output)
        return {'path':str(output), 'sha256':sha256(output.read_bytes()).hexdigest(), 'verification':{'fixture':True, 'route':'wps_readonly_recheck_pywin32'}}
    def verify(self, step, source, folder, receipt):
        return receipt['verification'] == {'fixture':True}


def test_saved_recheck_readonly_and_parent_unchanged(saved):
    obj, prefix, prior = saved
    root = Path(obj['root'])
    before = snapshot(root)
    child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    assert snapshot(root) == before
    assert child['manifest']['steps'] == obj['manifest']['steps'][1:]
    assert child['manifest']['origin']['kind'] == 'saved_recheck'
    assert not (Path(child['root']) / 'approval.json').exists()
    batch.approve(child['root'], child['manifest_sha256'])
    driver = Readonly()
    result = batch.run(child['root'], driver)
    assert result['state'] == 'complete' and len(driver.calls) == 1
    assert driver.calls[0][2] == prior
    assert snapshot(root) == before
    assert batch.run(child['root'], driver)['state'] == 'complete' and len(driver.calls) == 1


def test_saved_recheck_rejects_plain_writer_before_claim(saved):
    obj, prefix, _ = saved
    root = Path(obj['root'])
    child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    batch.approve(child['root'], child['manifest_sha256'])
    with pytest.raises(ComputerError, match='batch_saved_readonly_backend_required'):
        batch.run(child['root'], prefix)
    assert not (Path(child['root']) / 'step-00').exists()


@pytest.mark.parametrize('change', ['missing_intent','unknown_worker','failed_native','wrong_intent','receipt','changed_output'])
def test_saved_rejects_evidence_or_output_tampering(saved, change):
    obj, prefix, prior = saved
    root = Path(obj['root'])
    if change == 'missing_intent': (prior / 'native-intent.json').unlink()
    elif change == 'unknown_worker': (prior / 'worker-result.json').write_text('{"state":"unknown","code":"x"}', encoding='utf-8')
    elif change == 'failed_native': (prior / 'native-outcome.json').write_text('{"state":"failed","code":"x"}', encoding='utf-8')
    elif change == 'wrong_intent': (prior / 'native-intent.json').write_text('{}', encoding='utf-8')
    elif change == 'receipt': write_new(prior / 'receipt.json', {})
    elif change == 'changed_output':
        child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
        (prior / 'native-output.xlsx').write_bytes(b'changed')
        with pytest.raises(ComputerError, match='batch_origin_changed'):
            batch.inspect(child['root'], Readonly())
        return
    with pytest.raises((ComputerError, OSError)):
        batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])


def test_saved_scope_cannot_expand(saved):
    obj, prefix, _ = saved
    root = Path(obj['root'])
    child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    manifest = child['manifest']
    with pytest.raises(ComputerError, match='batch_origin_outputs_changed'):
        batch._manifest(manifest['sources'], manifest['steps'] + obj['manifest']['steps'][:1], manifest['origin'])


def test_recheck_route_uses_dedicated_verifier_even_for_base_backend(saved, monkeypatch):
    from agent_service import office_action_recheck
    obj, prefix, prior = saved
    root = Path(obj['root'])
    child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    batch.approve(child['root'], child['manifest_sha256'])
    verified = []
    class Dedicated:
        def __init__(self, *, pilot): assert pilot is False
        def verify(self, step, source, folder, receipt):
            verified.append(folder)
            return True
    class RouteDriver(Readonly):
        def recheck(self, step, source, folder, prior, stop):
            result = super().recheck(step, source, folder, prior, stop)
            result['verification']['route'] = 'wps_readonly_recheck_pywin32'
            return result
        def verify(self, *args):
            pytest.fail('readonly route must not use generic verifier')
    monkeypatch.setattr(office_action_recheck, 'NativeBackend', Dedicated)
    assert batch.run(child['root'], RouteDriver())['state'] == 'complete'
    assert batch.inspect(child['root'], prefix)['state'] == 'complete'
    assert len(verified) >= 2


def test_saved_recheck_rejects_non_readonly_route(saved):
    obj, prefix, _ = saved
    root = Path(obj['root'])
    child = batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    batch.approve(child['root'], child['manifest_sha256'])
    class BadRoute(Readonly):
        def recheck(self, *args):
            result = super().recheck(*args)
            result['verification']['route'] = 'normal_writer'
            return result
    with pytest.raises(ComputerError, match='batch_saved_output_changed'):
        batch.run(child['root'], BadRoute())
    assert batch.inspect(child['root'], prefix)['state'] == 'unknown'


def test_preservation_failure_never_creates_successor(saved, monkeypatch):
    obj, prefix, _ = saved
    root = Path(obj['root'])
    before = set(root.parent.glob('office-batch-*'))
    def reject(*args):
        raise ValueError('preservation_failed')
    monkeypatch.setattr(native, 'validate_result', reject)
    with pytest.raises(ValueError, match='preservation_failed'):
        batch.recover_saved(root, prefix, root.parent, obj['manifest_sha256'])
    assert set(root.parent.glob('office-batch-*')) == before
