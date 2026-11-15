"""Exact information-routing inheritance; all Office records are synthetic here."""
from copy import deepcopy
from hashlib import sha256

import pytest

from agent_service import office_edit_adapter as adapter, office_stable_release as stable
from agent_service.computer import digest, read_record, write_new
from test_office_stable_verified import verified, promote, replace


@pytest.fixture
def archived(verified, monkeypatch):
    v = verified
    v['active'].extend({'complete': True, 'pending': False} for _ in range(10))
    promote(v)
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', v['root'].name)
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE_POLICY', stable._policy_sha256())
    monkeypatch.setattr(stable, '_INFORMATION_TASK_PAIR', (None, 'unused-synthetic-target'))
    return v


def test_archived_verified_source_authenticates_old_policy_and_preserves_records(archived, monkeypatch):
    root = archived['root']
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
    monkeypatch.setattr(stable, '_policy_sha256', lambda: 'f' * 64)
    records = stable._qualification(root)
    assert {'stable-request.json', 'stable-review.json', 'stable-release.json'} <= set(records)
    assert all((root / name).read_bytes() == data and (root / name).stat().st_mtime_ns == stamp
               for name, (data, stamp) in before.items())


@pytest.mark.parametrize('count', [0, 9, 11])
def test_exact_ten_original_active_records_required(archived, count):
    archived['active'][:] = [{'complete': True, 'pending': False} for _ in range(count)]
    with pytest.raises(adapter.AdapterError, match='source_active_changed'):
        stable._qualification(archived['root'])


@pytest.mark.parametrize('complete,pending', [(False, False), (True, True), (False, True)])
def test_incomplete_or_pending_source_cannot_inherit(archived, complete, pending):
    archived['active'][3].update(complete=complete, pending=pending)
    with pytest.raises(adapter.AdapterError, match='source_active_changed'):
        stable._qualification(archived['root'])


def test_source_failure_latch_disqualifies_even_with_all_success_receipts(archived):
    write_new(archived['root'] / 'stable-failure.json', {'synthetic': True})
    with pytest.raises(adapter.AdapterError, match='source_failure'):
        stable._qualification(archived['root'])


def test_existing_failed_result_disqualifies_source(archived, monkeypatch):
    monkeypatch.setattr(stable, '_failed_results', lambda root: [{'file': 'historical-unknown'}])
    with pytest.raises(adapter.AdapterError, match='source_failure'):
        stable._qualification(archived['root'])


@pytest.mark.parametrize('filename,field,value', [
    ('stable-request.json', 'authorization', 'changed'),
    ('stable-request.json', 'policy_sha256', '0' * 64),
    ('stable-review.json', 'request_sha256', '0' * 64),
    ('stable-review.json', 'policy_sha256', '0' * 64),
    ('stable-release.json', 'review_sha256', '0' * 64),
    ('stable-release.json', 'source_candidate', '0' * 64),
])
def test_entire_original_request_review_release_chain_required(archived, filename, field, value):
    path = archived['root'] / filename
    record = read_record(path)
    record[field] = value
    replace(path, record)
    with pytest.raises(adapter.AdapterError):
        stable._qualification(archived['root'])


def test_original_check_log_hash_is_still_required(archived):
    archived['log'].write_text('changed after approval', encoding='utf-8')
    with pytest.raises(adapter.AdapterError, match='checks_changed'):
        stable._qualification(archived['root'])


def test_original_native_evidence_reader_is_not_skipped(archived):
    archived['stage']['complete'] = False
    with pytest.raises(adapter.AdapterError, match='trial_required'):
        stable._qualification(archived['root'])


def test_other_stable_candidate_is_not_accepted(archived, monkeypatch):
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', '0' * 64)
    with pytest.raises(adapter.AdapterError, match='source_not_legacy'):
        stable._qualification(archived['root'])


@pytest.fixture
def exact_pair(tmp_path, monkeypatch):
    code = tmp_path / 'code'
    code.mkdir()
    controls = {}
    for name, functions in stable._CONTROL.items():
        lines = []
        for function in sorted(f for f in functions if '.' not in f):
            lines.append(f'def {function}():\n    return None\n')
        for cls in sorted({f.split('.')[0] for f in functions if '.' in f}):
            lines.append(f'class {cls}:\n')
            for function in sorted(f.split('.')[1] for f in functions if f.startswith(cls + '.')):
                lines.append(f'    def {function}(self):\n        return None\n')
        controls[name] = '\n'.join(lines)
        (code / name).write_bytes(controls[name].encode())
    (code / 'worker.py').write_bytes(b'unchanged native worker')
    old_task, new_task = b'old audited routing bytes', b'new audited routing bytes'
    (code / 'windows_task.py').write_bytes(new_task)
    names = (*controls, 'worker.py', 'windows_task.py')
    monkeypatch.setattr(adapter, '__file__', str(code / 'office_edit_adapter.py'))
    monkeypatch.setattr(adapter, '_SOURCES', names)
    def current():
        return {**{name: sha256((code / name).read_bytes()).hexdigest() for name in names},
                '../run_jarvis_edit_adapter.py': None}
    monkeypatch.setattr(adapter, 'implementation_sha256', lambda: digest(current()))
    source_files = current()
    source_files['windows_task.py'] = sha256(old_task).hexdigest()
    manifest = {'implementation_sha256': digest(source_files), 'scope': 'synthetic'}
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', digest(manifest))
    monkeypatch.setattr(stable, '_INFORMATION_TASK_PAIR', (sha256(old_task).hexdigest(), sha256(new_task).hexdigest()))
    return {'code': code, 'controls': controls, 'files': source_files, 'manifest': manifest, 'current': current}


def test_only_exact_task_pair_with_every_other_dependency_identical_inherits(exact_pair):
    p = exact_pair
    assert stable._compatibility(p['manifest'], p['files'], p['controls']) == p['current']()


@pytest.mark.parametrize('name', ['worker.py', 'office_edit_adapter.py', 'office_edit_adapter_panel.py', 'computer_goal_panel.py'])
def test_even_masked_control_edits_are_forbidden_for_information_inheritance(exact_pair, name):
    p = exact_pair
    with (p['code'] / name).open('ab') as stream:
        stream.write(b'\n# unrelated change\n')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


def test_unknown_future_windows_task_bytes_do_not_inherit(exact_pair):
    p = exact_pair
    (p['code'] / 'windows_task.py').write_bytes(b'future unreviewed route')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


def test_other_source_manifest_cannot_use_same_task_pair(exact_pair):
    p = exact_pair
    changed = dict(p['manifest'], scope='different source')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(changed, p['files'], p['controls'])
