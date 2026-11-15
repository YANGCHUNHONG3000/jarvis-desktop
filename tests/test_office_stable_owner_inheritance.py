"""The Word owner compatibility fix inherits only its exact two-file bundle."""
from hashlib import sha256

import pytest

from agent_service import office_edit_adapter as adapter, office_stable_release as stable
from agent_service.computer import digest
from test_office_stable_information_inheritance import exact_pair


@pytest.fixture
def owner_pair(exact_pair, monkeypatch):
    p = exact_pair
    name = 'interaction_recovery.py'
    old, new = b'original exact inventory', b'exact reviewed Word owner alias'
    (p['code'] / name).write_bytes(new)
    previous = p['current']
    def current():
        return {**previous(), name: sha256((p['code'] / name).read_bytes()).hexdigest()}
    monkeypatch.setattr(adapter, '_SOURCES', (*adapter._SOURCES, name))
    monkeypatch.setattr(adapter, 'implementation_sha256', lambda: digest(current()))
    p['files'][name] = sha256(old).hexdigest()
    p['manifest']['implementation_sha256'] = digest(p['files'])
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', digest(p['manifest']))
    monkeypatch.setattr(stable, '_POSTCONDITION_TASK_PAIR', stable._INFORMATION_TASK_PAIR)
    monkeypatch.setattr(stable, '_WORD_OWNER_RECOVERY_PAIR', (sha256(old).hexdigest(), sha256(new).hexdigest()))
    return {**p, 'current': current}


def test_exact_two_file_bundle_inherits(owner_pair):
    p = owner_pair
    assert stable._compatibility(p['manifest'], p['files'], p['controls']) == p['current']()


@pytest.mark.parametrize('name', ['interaction_recovery.py', 'windows_task.py', 'worker.py',
                                'office_edit_adapter.py', 'office_edit_adapter_panel.py', 'computer_goal_panel.py'])
def test_any_unreviewed_file_change_rejects(owner_pair, name):
    p = owner_pair
    with (p['code'] / name).open('ab') as stream:
        stream.write(b'\nunreviewed change')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


def test_owner_pair_cannot_borrow_another_task_pair(owner_pair, monkeypatch):
    p = owner_pair
    monkeypatch.setattr(stable, '_POSTCONDITION_TASK_PAIR', ('0' * 64, '1' * 64))
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


def test_owner_pair_is_bound_to_original_source(owner_pair):
    p = owner_pair
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(dict(p['manifest'], scope='other source'), p['files'], p['controls'])


def test_unknown_old_inventory_hash_cannot_be_rekeyed(owner_pair, monkeypatch):
    p = owner_pair
    files = {**p['files'], 'interaction_recovery.py': sha256(b'other original inventory').hexdigest()}
    manifest = {**p['manifest'], 'implementation_sha256': digest(files)}
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', digest(manifest))
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(manifest, files, p['controls'])
