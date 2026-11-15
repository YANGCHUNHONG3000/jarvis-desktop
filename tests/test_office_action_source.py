"""Explicit batch source registration tests; driver below is an offline fixture."""
from pathlib import Path

import pytest

from agent_service import office_action_batch as batch, office_action_source as source, office_handoff as handoff
from test_office_action_batch import Driver, setup, prepared


class NativeNamedDriver(Driver):
    def execute(self, step, record, folder, stop):
        result = super().execute(step, record, folder, stop)
        old = Path(result['path'])
        new = old.with_name('native-output' + old.suffix)
        old.rename(new)
        result['path'] = str(new)
        return result


@pytest.fixture
def complete(setup, monkeypatch):
    obj = prepared(setup)
    driver = NativeNamedDriver()
    result = batch.run(obj['root'], driver)
    monkeypatch.setattr(source, '_backend', lambda:driver)
    monkeypatch.setattr(source, 'BASE', setup[0] / 'registry')
    records = [{'path':item['path'], 'sha256':item['sha256']} for item in result['outputs']]
    return obj, records, setup[0] / 'registry', driver


def test_explicit_registration_is_stable_and_reverified(complete):
    obj, records, registry, driver = complete
    refs = handoff.select_outputs(records, action_batch=obj['root'], action_registry=registry)
    assert len(refs) == 1 and refs[0]['kind'] == 'office_action'
    handoff.verify_references([records[0]['path']], refs)
    assert handoff.select_outputs(records, action_batch=obj['root'], action_registry=registry) == refs
    assert handoff.select_outputs(records) == refs
    assert len(list(registry.iterdir())) == 2


def test_missing_batch_and_prefix_never_registered(setup, monkeypatch):
    obj = prepared(setup)
    driver = Driver()
    partial = batch.run(obj['root'], driver, pause_after_step=True)
    monkeypatch.setattr(source, '_backend', lambda:driver)
    registry = setup[0] / 'registry'
    with pytest.raises(ValueError, match='office_action_source_incomplete'):
        source.register(obj['root'], registry=registry)
    assert not registry.exists()
    with pytest.raises((ValueError, OSError)):
        source.register(setup[0] / 'invented', registry=registry)
    assert partial['state'] == 'paused'


def test_cannot_register_subset_or_substitute_other_artifact(complete):
    obj, records, registry, _ = complete
    foreign = [{'path':records[0]['path'], 'sha256':'0'*64}]
    with pytest.raises(ValueError, match='office_action_source_batch_mismatch'):
        handoff.select_outputs(foreign, action_batch=obj['root'], action_registry=registry)
    assert not registry.exists()


@pytest.mark.parametrize('target', ['index','registration','receipt','source','output'])
def test_any_evidence_tampering_blocks_reference(complete, target):
    obj, records, registry, _ = complete
    ref = handoff.select_outputs(records, action_batch=obj['root'], action_registry=registry)[0]
    root = Path(obj['root'])
    target_path = {'index':source._index_path(ref['artifact'], ref['sha256'], registry),
                   'registration':Path(ref['registration']), 'receipt':root / 'step-00' / 'receipt.json',
                   'source':Path(obj['manifest']['sources'][0]['path']), 'output':Path(ref['artifact'])}[target]
    target_path.write_bytes(target_path.read_bytes() + b' ')
    with pytest.raises((ValueError, OSError)):
        handoff.verify_references([ref['artifact']], [ref])


def test_forged_reference_and_bare_managed_path_denied(complete):
    obj, records, registry, _ = complete
    with pytest.raises((ValueError, OSError)):
        handoff.select_outputs(records)
    ref = handoff.select_outputs(records, action_batch=obj['root'], action_registry=registry)[0]
    altered = dict(ref, registration_sha256='1'*64)
    with pytest.raises(ValueError):
        handoff.verify_references([ref['artifact']], [altered])
    assert handoff.select_outputs(records) == [ref]


def test_existing_edited_artifact_dispatch_unchanged(tmp_path, monkeypatch):
    from agent_service import edited_artifact_source as edited
    path = str(tmp_path / 'edited-document.docx')
    expected = {'version':1, 'kind':'office_edit', 'artifact':path, 'sha256':'a'*64,
                'manifest_sha256':'b'*64, 'receipt_sha256':'c'*64}
    monkeypatch.setattr(edited, 'prepare_reference', lambda artifact, sha, base:expected)
    refs = handoff.select_outputs([{'path':path, 'sha256':'a'*64}])
    assert refs == [expected]
    handoff.verify_references([path], refs)


def test_final_batch_may_reference_ancestor_output_but_not_prefix(tmp_path, monkeypatch):
    from hashlib import sha256
    xlsx, word = tmp_path / 'source.xlsx', tmp_path / 'source.docx'
    xlsx.write_bytes(b'xlsx'); word.write_bytes(b'docx')
    items = [{'id':'s1','path':str(xlsx),'sha256':sha256(xlsx.read_bytes()).hexdigest()},
             {'id':'s2','path':str(word),'sha256':sha256(word.read_bytes()).hexdigest()}]
    steps = [{'id':'e1','source':'s1','op':'xlsx_sort','args':{'sheet':'Data','range':'A1:B2','key':'A','order':'ascending','header':True}},
             {'id':'e2','source':'s2','op':'word_table_align','args':{'table_index':0,'alignment':'center'}}]
    driver = NativeNamedDriver()
    monkeypatch.setattr(source, '_backend', lambda: driver)
    monkeypatch.setattr(source, 'BASE', tmp_path / 'registry')
    first = batch.prepare(tmp_path, items, steps)
    batch.approve(first['root'], first['manifest_sha256'])
    first_view = batch.run(first['root'], driver)
    registry = tmp_path / 'registry'
    first_records = [{'path':item['path'], 'sha256':item['sha256']} for item in first_view['outputs']]
    first_refs = handoff.select_outputs(first_records, action_batch=first['root'], action_registry=registry)
    origin = batch.capture_origin(first['root'], first_view['outputs'], driver)
    next_steps = [{'id':'e3','source':'s2','op':'word_table_align','args':{'table_index':0,'alignment':'left'}}]
    final = batch.prepare(tmp_path, first_view['outputs'], next_steps, origin=origin)
    batch.approve(final['root'], final['manifest_sha256'])
    final_view = batch.run(final['root'], driver)
    records = [{'path':item['path'], 'sha256':item['sha256']} for item in final_view['outputs']]
    with pytest.raises(ValueError, match='office_action_source_batch_mismatch'):
        handoff.select_outputs(records[:1], action_batch=final['root'], action_registry=registry)
    refs = handoff.select_outputs(records, action_batch=final['root'], action_registry=registry)
    assert refs[0] == first_refs[0]
    assert handoff.select_outputs(records) == refs
    assert refs[0]['artifact'].startswith(first['root']) and refs[1]['artifact'].startswith(final['root'])
    handoff.verify_references([ref['artifact'] for ref in refs], refs)
    ancestor = Path(first['root']) / 'step-00' / 'receipt.json'
    ancestor.write_bytes(ancestor.read_bytes() + b' ')
    with pytest.raises((OSError, ValueError)):
        handoff.verify_references([refs[1]['artifact']], [refs[1]])


def test_managed_action_outputs_never_use_external_route(complete, tmp_path):
    from agent_service.artifact_source import require_external_source_file
    obj, records, registry, _ = complete
    registered = handoff.select_outputs(records, action_batch=obj['root'], action_registry=registry)[0]
    with pytest.raises(ValueError, match='source_generated_requires_reference'):
        require_external_source_file(registered['artifact'], tmp_path / 'task-base')
    unknown = tmp_path / ('office-batch-' + 'a'*32) / 'step-03' / 'native-output.docx'
    unknown.parent.mkdir(parents=True)
    unknown.write_bytes(b'unknown')
    with pytest.raises(ValueError, match='source_generated_requires_reference'):
        require_external_source_file(unknown, tmp_path / 'task-base')
    genuine = tmp_path / 'user-files' / 'native-output.xlsx'
    genuine.parent.mkdir()
    genuine.write_bytes(b'external')
    assert require_external_source_file(genuine, tmp_path / 'task-base') == genuine
    unrelated = tmp_path / ('office-batch-' + 'b'*32) / 'step-03' / 'my-report.xlsx'
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b'external')
    assert require_external_source_file(unrelated, tmp_path / 'task-base') == unrelated
