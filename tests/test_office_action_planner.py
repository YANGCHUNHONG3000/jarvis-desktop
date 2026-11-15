from hashlib import sha256
import json
from pathlib import Path

import openpyxl
import pytest
from zipfile import ZipFile

from agent_service import office_action_planner as planner
from agent_service.computer import ComputerError, digest, write_new


class Client:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def complete(self, system, user, max_tokens):
        self.calls.append((system, user, max_tokens))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def source(path, name):
    return {'id': name, 'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}


@pytest.fixture
def inputs(tmp_path):
    path = tmp_path / 'data.xlsx'
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Data'
    sheet.append(['Name', 'Score'])
    sheet.append(['A', 10])
    book.save(path)
    book.close()
    return tmp_path, [source(path, 's1')]


def response():
    return {'kind':'plan', 'steps':[{'id':'e1', 'source':'s1', 'op':'xlsx_sort', 'args':{'sheet':'Data', 'range':'A1:B2', 'key':'B', 'order':'ascending', 'header':True}}]}


def test_plan_no_paths_and_requires_separate_approval(inputs):
    parent, sources = inputs
    root = planner.create(parent, 'Sort scores ascending', sources)['root']
    client = Client(response())
    result = planner.plan(root, client)
    assert result['state'] == 'review'
    assert len(client.calls) == 1
    sent = json.loads(client.calls[0][1])
    assert str(parent) not in client.calls[0][1]
    assert sent['sources'][0]['sheets'][0]['cells'][0]['value'] == 'Name'
    assert not (Path(result['batch_root']) / 'approval.json').exists()
    assert planner.plan(root, client) == result
    assert len(client.calls) == 1


def test_unknown_request_is_not_retried(inputs):
    root = planner.create(inputs[0], 'Sort scores', inputs[1])['root']
    client = Client(RuntimeError('timeout'))
    with pytest.raises(RuntimeError):
        planner.plan(root, client)
    assert planner.inspect(root)['state'] == 'pending'
    assert planner.plan(root, client)['state'] == 'pending'
    assert len(client.calls) == 1


def test_response_recovers_without_call(inputs):
    root = Path(planner.create(inputs[0], 'Sort scores', inputs[1])['root'])
    config = json.loads((root / 'config.json').read_text(encoding='utf-8'))
    write_new(root / 'intent.json', {'config_sha256':digest(config), 'system_sha256':digest(planner.SYSTEM), 'context_sha256':digest(config['context'])})
    write_new(root / 'response.json', response())
    client = Client(RuntimeError('must not call'))
    assert planner.plan(root, client)['state'] == 'review'
    assert not client.calls


def test_publication_unknown_stops(inputs, monkeypatch):
    root = planner.create(inputs[0], 'Sort scores', inputs[1])['root']
    client = Client(response())
    def broken(*args, **kwargs):
        raise RuntimeError('local crash')
    monkeypatch.setattr(planner.batch, 'prepare', broken)
    with pytest.raises(RuntimeError):
        planner.plan(root, client)
    assert planner.inspect(root)['state'] == 'publication_pending'
    assert planner.plan(root, client)['state'] == 'publication_pending'
    assert len(client.calls) == 1


@pytest.mark.parametrize('kind', ['clarify','unsupported'])
def test_refusal_does_not_create_batch(inputs, kind):
    root = planner.create(inputs[0], 'Unclear task', inputs[1])['root']
    result = planner.plan(root, Client({'kind':kind, 'reason':'Needs more detail'}))
    assert result == {'state':kind, 'reason':'Needs more detail'}
    assert not list(inputs[0].glob('office-batch-*'))


def test_extra_path_or_unknown_operation_rejected(inputs):
    root = planner.create(inputs[0], 'Sort', inputs[1])['root']
    proposal = response()
    proposal['steps'][0]['path'] = 'C:/unsafe.xlsx'
    with pytest.raises(ComputerError):
        planner.plan(root, Client(proposal))
    assert not list(inputs[0].glob('office-batch-*'))


def test_source_changed_stops_recovery(inputs):
    root = planner.create(inputs[0], 'Sort', inputs[1])['root']
    Path(inputs[1][0]['path']).write_bytes(b'changed')
    client = Client(response())
    with pytest.raises(ComputerError, match='batch_source_changed'):
        planner.plan(root, client)
    assert not client.calls


def test_word_metadata_and_limit(tmp_path):
    path = tmp_path / 'word.docx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl><w:tr><w:tc><w:p><w:r><w:t>Status</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
    result = planner.create(tmp_path, 'Align table center', [source(path, 's1')])
    assert result['context']['sources'][0]['tables'] == [{'index':0, 'rows':[['Status']]}]
    proposal = {'kind':'plan','steps':[{'id':'e1','source':'s1','op':'word_table_align','args':{'table_index':0,'alignment':'center'}}]}
    assert planner.plan(result['root'], Client(proposal))['state'] == 'review'


def test_large_workbook_rejected_without_model(inputs):
    path = Path(inputs[1][0]['path'])
    book = openpyxl.load_workbook(path)
    book.active['A41'] = 'outside bound'
    book.save(path)
    book.close()
    with pytest.raises(ComputerError, match='office_planning_content_limit'):
        planner.create(inputs[0], 'Sort', [source(path, 's1')])


def test_unobserved_sheet_or_table_is_not_published(inputs):
    root = planner.create(inputs[0], 'Sort', inputs[1])['root']
    proposal = response()
    proposal['steps'][0]['args']['sheet'] = 'Invented'
    with pytest.raises(ComputerError, match='office_planning_target_unknown'):
        planner.plan(root, Client(proposal))
    assert not list(inputs[0].glob('office-batch-*'))


def test_handoff_binds_parent_evidence_and_exact_outputs(inputs, monkeypatch):
    from shutil import copyfile
    from agent_service import office_action_batch as batch, office_action_native as native

    class VerifiedDriver:
        def execute(self, step, source_record, folder, stop):
            output = folder / 'output.xlsx'
            copyfile(source_record['path'], output)
            return {'path': str(output), 'sha256': sha256(output.read_bytes()).hexdigest(), 'verification': {'fixture': True}}

        def verify(self, step, source_record, folder, receipt):
            return receipt['verification'] == {'fixture': True}

    parent = batch.prepare(inputs[0], inputs[1], response()['steps'])
    batch.approve(parent['root'], parent['manifest_sha256'])
    outputs = batch.run(parent['root'], VerifiedDriver())['outputs']
    monkeypatch.setattr(native, 'NativeBackend', lambda *, pilot: VerifiedDriver())
    with pytest.raises(ComputerError, match='batch_origin_outputs_changed'):
        planner.create(inputs[0], 'Sort', inputs[1], parent_batch=parent['root'])
    planning = planner.create(inputs[0], 'Sort', outputs, parent_batch=parent['root'])
    child = planner.plan(planning['root'], Client(response()))
    assert child['manifest']['origin']['root'] == parent['root']
    assert batch.inspect(child['batch_root'], VerifiedDriver())['state'] == 'review'
    evidence = Path(parent['root']) / 'step-00' / 'receipt.json'
    evidence.write_text(evidence.read_text(encoding='utf-8') + ' ', encoding='utf-8')
    with pytest.raises(ComputerError, match='batch_origin_changed'):
        batch.inspect(child['batch_root'], VerifiedDriver())


def test_numeric_step_legacy_cached_response_recovers_without_model(inputs):
    root = Path(planner.create(inputs[0], 'Sort scores', inputs[1])['root'])
    config = json.loads((root / 'config.json').read_text(encoding='utf-8'))
    guidance = 'Use unique short step IDs, preferably e1, e2, e3.\n'
    assert guidance in planner.SYSTEM
    legacy_system = planner.SYSTEM.replace(guidance, '')
    write_new(root / 'intent.json', {'config_sha256':digest(config), 'system_sha256':digest(legacy_system), 'context_sha256':digest(config['context'])})
    cached = response()
    cached['steps'][0]['id'] = '1'
    write_new(root / 'response.json', cached)
    client = Client(RuntimeError('must not call'))
    result = planner.plan(root, client)
    assert result['state'] == 'review'
    assert result['manifest']['steps'][0]['id'] == '1'
    assert not client.calls


def test_other_legacy_system_hash_is_not_accepted(inputs):
    root = Path(planner.create(inputs[0], 'Sort scores', inputs[1])['root'])
    config = json.loads((root / 'config.json').read_text(encoding='utf-8'))
    write_new(root / 'intent.json', {'config_sha256':digest(config), 'system_sha256':digest('different system'), 'context_sha256':digest(config['context'])})
    write_new(root / 'response.json', response())
    client = Client(RuntimeError('must not call'))
    with pytest.raises(ComputerError, match='office_planning_intent_changed'):
        planner.plan(root, client)
    assert not client.calls
