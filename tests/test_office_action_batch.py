from hashlib import sha256
from pathlib import Path

import pytest

from agent_service import office_action_batch as batch
from agent_service.computer import ComputerError, read_record
from agent_service.office_workflow import _owner


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


class Driver:
    def __init__(self):
        self.calls = []
        self.fail = False

    def execute(self, step, source, step_dir, stop):
        self.calls.append(step['id'])
        if self.fail:
            raise RuntimeError('uncertain')
        path = step_dir / ('output' + Path(source['path']).suffix)
        path.write_bytes(Path(source['path']).read_bytes() + step['id'].encode())
        return {'path': str(path), 'sha256': sha(path), 'verification': {'native': True}}

    def verify(self, step, source, step_dir, receipt):
        return receipt['verification'] == {'native': True}


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'source.xlsx'
    path.write_bytes(b'original')
    sources = [{'id': 's1', 'path': str(path), 'sha256': sha(path)}]
    steps = [
        {'id': 'e1', 'source': 's1', 'op': 'xlsx_sort', 'args': {'sheet': 'Sheet1', 'range': 'A1:C5', 'key': 'B', 'order': 'ascending', 'header': True}},
        {'id': 'e2', 'source': 's1', 'op': 'xlsx_filter', 'args': {'sheet': 'Sheet1', 'range': 'A1:C5', 'field': 'C', 'value': 'ok'}},
    ]
    return tmp_path, sources, steps


def prepared(setup):
    parent, sources, steps = setup
    obj = batch.prepare(parent, sources, steps)
    batch.approve(obj['root'], obj['manifest_sha256'])
    return obj


def test_restart_lineage_and_pause(setup):
    obj = prepared(setup)
    driver = Driver()
    first = batch.run(obj['root'], driver, pause_after_step=True)
    assert first['state'] == 'paused' and driver.calls == ['e1']
    assert batch.inspect(obj['root'], driver)['next_index'] == 1
    done = batch.run(obj['root'], driver)
    assert done['state'] == 'complete' and driver.calls == ['e1', 'e2']
    assert Path(done['outputs'][0]['path']).read_bytes() == b'originale1e2'
    assert batch.run(obj['root'], driver)['state'] == 'complete'
    assert driver.calls == ['e1', 'e2']
    claim = read_record(Path(obj['root']) / 'step-01' / 'claim.json')
    assert claim['source'] == first['outputs'][0]


def test_unknown_claim_never_replayed(setup):
    obj = prepared(setup)
    driver = Driver()
    driver.fail = True
    with pytest.raises(RuntimeError):
        batch.run(obj['root'], driver)
    assert batch.inspect(obj['root'], driver)['state'] == 'unknown'
    with pytest.raises(ComputerError, match='batch_not_ready'):
        batch.run(obj['root'], driver)
    assert driver.calls == ['e1']
    assert (Path(obj['root']) / 'step-00' / 'failure.json').is_file()


def test_original_changed_stops_restart(setup):
    obj = prepared(setup)
    driver = Driver()
    batch.run(obj['root'], driver, pause_after_step=True)
    Path(setup[1][0]['path']).write_bytes(b'changed')
    with pytest.raises(ComputerError, match='batch_source_changed'):
        batch.run(obj['root'], driver)
    assert driver.calls == ['e1']


def test_output_changed_stops_restart(setup):
    obj = prepared(setup)
    driver = Driver()
    first = batch.run(obj['root'], driver, pause_after_step=True)
    Path(first['outputs'][0]['path']).write_bytes(b'tampered')
    with pytest.raises(ComputerError, match='batch_source_changed'):
        batch.run(obj['root'], driver)
    assert driver.calls == ['e1']


def test_stop_and_approval(setup):
    obj = batch.prepare(*setup)
    driver = Driver()
    with pytest.raises(ComputerError, match='batch_approval_mismatch'):
        batch.approve(obj['root'], 'bad')
    with pytest.raises(ComputerError, match='batch_not_ready'):
        batch.run(obj['root'], driver)
    batch.approve(obj['root'], obj['manifest_sha256'])
    assert batch.run(obj['root'], driver, stop=lambda: True)['state'] == 'paused'
    assert not driver.calls


@pytest.mark.parametrize('args', [
    {'sheet':'X', 'range':'A1:C5', 'key':'D', 'order':'ascending', 'header':True},
    {'sheet':'X', 'range':'A0:C5', 'key':'A', 'order':'ascending', 'header':True},
    {'sheet':'X', 'range':'C5:A1', 'key':'A', 'order':'ascending', 'header':True},
    {'sheet':'X', 'range':'A1:C5', 'key':'A', 'order':'ascending', 'header':True, 'macro':'x'},
])
def test_rejects_unbounded_or_extra_args(setup, args):
    parent, sources, steps = setup
    steps[0]['args'] = args
    with pytest.raises(ComputerError):
        batch.prepare(parent, sources, steps)


def test_word_alignment_and_wrong_extension(setup):
    parent, sources, _ = setup
    word = parent / 'doc.docx'
    word.write_bytes(b'doc')
    sources = [{'id':'s2', 'path':str(word), 'sha256':sha(word)}]
    steps = [{'id':'w1', 'source':'s2', 'op':'word_table_align', 'args':{'table_index':0, 'alignment':'center'}}]
    obj = batch.prepare(parent, sources, steps)
    batch.approve(obj['root'], obj['manifest_sha256'])
    assert batch.run(obj['root'], Driver())['state'] == 'complete'
    steps[0]['op'] = 'xlsx_sort'
    with pytest.raises(ComputerError):
        batch.prepare(parent, sources, steps)


def test_owner_blocks_concurrent_run(setup):
    obj = prepared(setup)
    with _owner(Path(obj['root'])):
        with pytest.raises(ValueError, match='workflow_busy'):
            batch.run(obj['root'], Driver())


def test_output_outside_step_is_unknown(setup):
    obj = prepared(setup)
    class Bad(Driver):
        def execute(self, step, source, step_dir, stop):
            return {'path': source['path'], 'sha256': source['sha256'], 'verification': {'native': True}}
    with pytest.raises(ComputerError, match='batch_output_invalid'):
        batch.run(obj['root'], Bad())
    assert batch.inspect(obj['root'], Driver())['state'] == 'unknown'


def test_claim_without_receipt_remains_unknown(setup):
    obj = prepared(setup)
    root = Path(obj['root'])
    folder = root / 'step-00'
    folder.mkdir()
    from agent_service.computer import write_new
    write_new(folder / 'claim.json', {'manifest_sha256': obj['manifest_sha256'], 'index': 0,
              'step': setup[2][0], 'source': setup[1][0], 'previous_receipt_sha256': None})
    driver = Driver()
    assert batch.inspect(root, driver)['state'] == 'unknown'
    with pytest.raises(ComputerError, match='batch_not_ready'):
        batch.run(root, driver)
    assert not driver.calls


def test_backend_verification_failure_blocks(setup):
    obj = prepared(setup)
    class Reject(Driver):
        def verify(self, *args):
            return False
    driver = Reject()
    with pytest.raises(ComputerError, match='batch_verification_failed'):
        batch.run(obj['root'], driver)
    assert batch.inspect(obj['root'], driver)['state'] == 'unknown'


def test_changed_manifest_invalidates_approval(setup):
    obj = prepared(setup)
    import json
    path = Path(obj['root']) / 'manifest.json'
    value = json.loads(path.read_text(encoding='utf-8'))
    value['steps'][0]['args']['order'] = 'descending'
    path.write_text(json.dumps(value), encoding='utf-8')
    with pytest.raises(ComputerError, match='batch_approval_changed'):
        batch.run(obj['root'], Driver())
