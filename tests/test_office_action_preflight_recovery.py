"""Pre-intent failure recovery is restricted to proven, unchanged local copies."""
from hashlib import sha256
from pathlib import Path

import pytest

from agent_service import office_action_batch as batch
from agent_service.computer import ComputerError, read_record, write_new
from test_office_action_batch import Driver, prepared, setup


class PreflightFailure(Driver):
    def execute(self, step, source, folder, stop):
        output = folder / ('native-output' + Path(source['path']).suffix)
        output.write_bytes(Path(source['path']).read_bytes())
        write_new(folder / 'worker-request.json', {'step':step, 'source':source, 'execution_fingerprint':'a'*64})
        write_new(folder / 'native-request.json', {'schema':1, 'step':step, 'source':source, 'path':str(output)})
        write_new(folder / 'native-outcome.json', {'state':'failed', 'code':'office_action_native_failed'})
        write_new(folder / 'worker-result.json', {'state':'failed', 'code':'AttributeError'})
        raise RuntimeError('failed before intent')


@pytest.fixture
def failed(setup):
    obj = prepared(setup)
    prefix = Driver()
    batch.run(obj['root'], prefix, pause_after_step=True)
    with pytest.raises(RuntimeError):
        batch.run(obj['root'], PreflightFailure())
    return obj, prefix, Path(obj['root']) / 'step-01'


def snapshot(root):
    return {str(path.relative_to(root)):(sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in root.rglob('*') if path.is_file()}


def test_recover_only_remaining_and_never_modify_parent(failed):
    obj, backend, folder = failed
    root = Path(obj['root'])
    before = snapshot(root)
    child = batch.recover_preflight(root, backend, root.parent, obj['manifest_sha256'])
    assert snapshot(root) == before
    assert child['manifest']['steps'] == obj['manifest']['steps'][1:]
    assert child['manifest']['sources'] == batch.inspect(root, backend)['outputs']
    assert child['manifest']['origin']['kind'] == 'preflight'
    assert not (Path(child['root']) / 'approval.json').exists()
    again = batch.recover_preflight(root, backend, root.parent, obj['manifest_sha256'])
    assert again['root'] == child['root'] and snapshot(root) == before
    assert batch.inspect(child['root'], backend)['state'] == 'review'


@pytest.mark.parametrize('change', ['write_intent', 'changed_copy', 'claim_only', 'native_unknown', 'worker_missing', 'receipt_present'])
def test_unproven_or_changed_effect_cannot_recover(failed, change):
    obj, backend, folder = failed
    if change == 'write_intent': write_new(folder / 'native-intent.json', {'state':'intent'})
    elif change == 'changed_copy': (folder / 'native-output.xlsx').write_bytes(b'changed')
    elif change == 'claim_only': (folder / 'native-outcome.json').unlink()
    elif change == 'native_unknown':
        (folder / 'native-outcome.json').write_text('{"state":"unknown","code":"unknown"}', encoding='utf-8')
    elif change == 'worker_missing': (folder / 'worker-result.json').unlink()
    else: write_new(folder / 'receipt.json', {})
    with pytest.raises((ComputerError, OSError)):
        batch.recover_preflight(obj['root'], backend, Path(obj['root']).parent, obj['manifest_sha256'])


def test_successor_scope_expansion_and_changed_parent_are_rejected(failed):
    obj, backend, folder = failed
    root = Path(obj['root'])
    child = batch.recover_preflight(root, backend, root.parent, obj['manifest_sha256'])
    manifest = child['manifest']
    expanded = manifest['steps'] + obj['manifest']['steps'][:1]
    with pytest.raises(ComputerError, match='batch_origin_outputs_changed'):
        batch._manifest(manifest['sources'], expanded, manifest['origin'])
    (folder / 'native-output.xlsx').write_bytes(b'altered')
    with pytest.raises(ComputerError, match='batch_origin_changed'):
        batch.inspect(child['root'], backend)


def test_reject_wrong_approval_and_parent(failed, tmp_path):
    obj, backend, folder = failed
    with pytest.raises(ComputerError, match='batch_approval_mismatch'):
        batch.recover_preflight(obj['root'], backend, Path(obj['root']).parent, 'bad')
    other = tmp_path / 'different'
    other.mkdir()
    with pytest.raises(ComputerError, match='batch_preflight_parent_invalid'):
        batch.recover_preflight(obj['root'], backend, other, obj['manifest_sha256'])
