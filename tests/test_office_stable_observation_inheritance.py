"""Only exact reviewed observation pairs may reuse native evidence."""
from hashlib import sha256

import pytest

from agent_service import office_edit_adapter as adapter, office_stable_release as stable
from agent_service.computer import digest
from test_office_stable_information_inheritance import exact_pair


@pytest.fixture(params=['_OBSERVATION_TASK_PAIR', '_POSTCONDITION_TASK_PAIR'])
def observation_pair(exact_pair, monkeypatch, request):
    pair = stable._INFORMATION_TASK_PAIR
    monkeypatch.setattr(stable, request.param, pair)
    monkeypatch.setattr(stable, '_INFORMATION_TASK_PAIR', (pair[0], '0' * 64))
    return exact_pair


def test_additional_exact_observation_pair_inherits_only_unchanged_office(observation_pair):
    p = observation_pair
    assert stable._compatibility(p['manifest'], p['files'], p['controls']) == p['current']()


@pytest.mark.parametrize('replacement', [b'nearby task bytes', b'future observation optimization'])
def test_nearby_or_future_task_bytes_cannot_inherit(observation_pair, replacement):
    p = observation_pair
    (p['code']/'windows_task.py').write_bytes(replacement)
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


@pytest.mark.parametrize('name', ['worker.py', 'office_edit_adapter.py',
                                'office_edit_adapter_panel.py', 'computer_goal_panel.py'])
def test_additional_pair_does_not_permit_other_dependency_changes(observation_pair, name):
    p = observation_pair
    with (p['code']/name).open('ab') as stream:
        stream.write(b'\n# unrelated unreviewed change\n')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(p['manifest'], p['files'], p['controls'])


def test_additional_pair_is_bound_to_original_source_candidate(observation_pair):
    p = observation_pair
    altered = dict(p['manifest'], scope='another native qualification')
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(altered, p['files'], p['controls'])


def test_additional_pair_cannot_rekey_a_changed_source_implementation(observation_pair, monkeypatch):
    p = observation_pair
    changed_files = dict(p['files'], **{'windows_task.py': sha256(b'unknown old implementation').hexdigest()})
    manifest = dict(p['manifest'], implementation_sha256=digest(changed_files))
    monkeypatch.setattr(stable, '_INFORMATION_SOURCE', digest(manifest))
    with pytest.raises(adapter.AdapterError, match='executor_changed'):
        stable._compatibility(manifest, changed_files, p['controls'])
