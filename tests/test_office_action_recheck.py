"""Read-only recovery counterexamples; drivers here never invoke Office."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import zipfile

from lxml import etree as ET
import pytest

from agent_service import office_action_native as base
from agent_service import office_action_recheck as recheck


def _word(path):
    w = base.W
    document = f'<w:document xmlns:w="{w}"><w:body><w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid><w:tr><w:tc><w:tcPr/><w:p><w:r><w:t>keep</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', document)


class SavedThenFailed:
    def run(self, path, step, *, readonly, check, intent=None):
        assert readonly is False
        intent()
        with zipfile.ZipFile(path) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        tree = base._xml(parts['word/document.xml'])
        prop = tree.find(f'.//{{{base.W}}}tblPr')
        ET.SubElement(prop, f'{{{base.W}}}jc', {f'{{{base.W}}}val': 'center'})
        parts['word/document.xml'] = ET.tostring(tree)
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in parts.items():
                archive.writestr(name, data)
        raise RuntimeError('offline simulation: native save completed, later validation failed')


class ReadOnly:
    def __init__(self, mutate=False):
        self.calls = []
        self.mutate = mutate

    def run(self, path, step, *, readonly, check, intent=None):
        assert readonly is True and intent is None
        assert not (path.stat().st_mode & stat.S_IWUSR), 'fresh copy must be OS read-only before the driver sees it'
        self.calls.append(readonly)
        check()
        if self.mutate:
            path.write_bytes(path.read_bytes() + b'changed')
        check()
        return {'native': 'KWPS', 'alignment': 1, 'content_and_merge': True}


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'source.docx'
    _word(path)
    source = {'id': 's1', 'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()}
    step = {'id': 'w1', 'source': 's1', 'op': 'word_table_align', 'args': {'table_index': 0, 'alignment': 'center'}}
    prior = tmp_path / 'prior'
    prior.mkdir()
    with pytest.raises(RuntimeError):
        base.NativeBackend(pilot=True, driver=SavedThenFailed()).execute(step, source, prior)
    folder = tmp_path / 'recheck'
    folder.mkdir()
    driver = ReadOnly()
    backend = recheck.NativeBackend(pilot=True, driver=driver)
    return step, source, prior, folder, driver, backend


def snapshot(setup):
    _, source, prior, _, _, _ = setup
    paths = [Path(source['path']), *prior.iterdir()]
    return {str(path): (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}


def test_recheck_makes_one_fresh_readonly_copy_and_keeps_history(setup):
    step, source, prior, folder, driver, backend = setup
    before = snapshot(setup)
    result = backend.recheck(step, source, folder, prior)
    assert set(result) == {'path', 'sha256', 'verification'}
    assert result['verification']['route'] == recheck.ROUTE
    assert Path(result['path']) == folder / 'native-output.docx'
    assert Path(result['path']).read_bytes() == (prior / 'native-output.docx').read_bytes()
    assert driver.calls == [True]
    verifier = recheck.NativeBackend(driver=driver)
    assert verifier.verify(step, source, folder, result) is True
    assert driver.calls == [True]
    assert snapshot(setup) == before
    assert json.loads((prior / 'native-outcome.json').read_text())['state'] == 'unknown'
    with pytest.raises(base.ActionError, match='already_started'):
        backend.recheck(step, source, folder, prior)


@pytest.mark.parametrize('target', ['native-request.json', 'native-intent.json', 'native-outcome.json', 'native-output.docx', 'source', 'copy'])
def test_history_or_copy_tampering_invalidates_new_receipt(setup, target):
    step, source, prior, folder, _, backend = setup
    result = backend.recheck(step, source, folder, prior)
    path = Path(source['path']) if target == 'source' else Path(result['path']) if target == 'copy' else prior / target
    if target == 'copy':
        # Simulate an attacker deliberately bypassing the OS attribute before
        # changing bytes; receipt validation must independently reject this.
        path.chmod(stat.S_IREAD | stat.S_IWRITE)
    path.write_bytes(path.read_bytes() + (b' ' if path.suffix == '.json' else b'changed'))
    with pytest.raises(base.ActionError):
        backend.verify(step, source, folder, result)


@pytest.mark.parametrize('kind', ['missing_intent', 'failed_outcome', 'verified_outcome', 'wrong_request', 'prior_receipt'])
def test_only_bound_unknown_saved_attempt_is_eligible(setup, kind):
    step, source, prior, folder, driver, backend = setup
    if kind == 'missing_intent':
        (prior / 'native-intent.json').rename(prior / 'intent-archived.json')
    elif kind in {'failed_outcome', 'verified_outcome'}:
        (prior / 'native-outcome.json').write_text(json.dumps({'state': kind.split('_')[0], 'code': 'no'}))
    elif kind == 'prior_receipt':
        (prior / 'receipt.json').write_text('{}')
    else:
        request = json.loads((prior / 'native-request.json').read_text())
        request['step']['args']['alignment'] = 'left'
        (prior / 'native-request.json').write_text(json.dumps(request))
    with pytest.raises(base.ActionError):
        backend.recheck(step, source, folder, prior)
    assert driver.calls == []


def test_tampered_prior_output_rejected_before_native(setup):
    step, source, prior, folder, driver, backend = setup
    path = prior / 'native-output.docx'
    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    parts['word/document.xml'] = parts['word/document.xml'].replace(b'keep', b'lost')
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    with pytest.raises(base.ActionError):
        backend.recheck(step, source, folder, prior)
    assert driver.calls == []


def test_bad_fresh_proof_cannot_be_replaced_with_old_verified_claim(setup):
    step, source, prior, folder, _, backend = setup
    result = backend.recheck(step, source, folder, prior)
    result['verification']['readback']['content_and_merge'] = False
    (folder / 'native-outcome.json').write_text(json.dumps({'state': 'verified', 'receipt': result}))
    with pytest.raises(base.ActionError, match='proof_invalid'):
        backend.verify(step, source, folder, result)


def test_readonly_driver_that_changes_bytes_fails_without_touching_old_attempt(setup):
    step, source, prior, folder, _, _ = setup
    before = snapshot(setup)
    driver = ReadOnly(mutate=True)
    backend = recheck.NativeBackend(pilot=True, driver=driver)
    with pytest.raises((base.ActionError, PermissionError)) as caught:
        backend.recheck(step, source, folder, prior)
    if isinstance(caught.value, base.ActionError):
        assert caught.value.safe_code == 'office_recheck_copy_changed'
    else:
        assert (folder / 'native-output.docx').read_bytes() == (prior / 'native-output.docx').read_bytes()
    assert driver.calls == [True]
    assert snapshot(setup) == before
    assert json.loads((folder / 'native-outcome.json').read_text())['state'] == 'failed'


@pytest.mark.skipif(os.name != 'nt', reason='Windows read-only file attribute enforcement')
def test_windows_denies_write_access_before_native_readonly_driver(setup):
    step, source, prior, folder, _, _ = setup
    before = snapshot(setup)
    class CheckOS(ReadOnly):
        def run(self, path, step, *, readonly, check, intent=None):
            assert not (path.stat().st_mode & stat.S_IWUSR)
            with pytest.raises(PermissionError):
                with path.open('ab'):
                    pass
            return super().run(path, step, readonly=readonly, check=check, intent=intent)
    driver = CheckOS()
    backend = recheck.NativeBackend(pilot=True, driver=driver)
    result = backend.recheck(step, source, folder, prior)
    assert driver.calls == [True]
    assert backend.verify(step, source, folder, result) is True
    assert snapshot(setup) == before
