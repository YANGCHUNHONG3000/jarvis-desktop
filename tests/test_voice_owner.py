"""Scoped local profile validation; no microphone, model loading or network."""
from hashlib import sha256
import json
import uuid

import numpy as np
import pytest

from agent_service.voice_owner import load_owner_profile, MODEL


def build(root, *, vector=None):
    folder = root/'data/voice_owner'/uuid.uuid4().hex
    folder.mkdir(parents=True)
    vector = np.ones(192, dtype=np.float32) if vector is None else vector
    np.save(folder/'owner.npy', vector, allow_pickle=False)
    validation = {'schema': 1, 'enrollment_id': folder.name, 'source_sha256': 'a'*64,
        'model': MODEL, 'method': 'offline_confirmed_recording', 'owner_confirmed': True,
        'normal_threshold': .30, 'barge_threshold': .34, 'negative_control_passed': True,
        'source_preserved': True, 'legacy_preserved': True, 'holdout_count': 12, 'holdout_passed': 12}
    config = {'schema': 1, 'enrollment_id': folder.name, 'model': MODEL,
        'source_sha256': 'a'*64, 'profile_sha256': '', 'validation_sha256': ''}
    save(folder, validation, config)
    return folder, validation, config


def save(folder, validation, config):
    receipt = json.dumps(validation).encode()
    (folder/'validation.json').write_bytes(receipt)
    config['validation_sha256'] = sha256(receipt).hexdigest()
    config['profile_sha256'] = sha256((folder/'owner.npy').read_bytes()).hexdigest()
    (folder.parent/'active.json').write_text(json.dumps(config), encoding='utf-8')


def test_no_selection_preserves_legacy_bytes(tmp_path):
    folder = tmp_path/'voiceprints'
    folder.mkdir()
    np.save(folder/'admin.npy', np.ones(192, dtype=np.float32), allow_pickle=False)
    before = (folder/'admin.npy').read_bytes()
    path, info = load_owner_profile(tmp_path)
    assert path == folder/'admin.npy' and info['kind'] == 'legacy_admin'
    assert (folder/'admin.npy').read_bytes() == before


def test_valid_import_binds_all_evidence_and_never_claims_live_acceptance(tmp_path):
    folder, _, config = build(tmp_path)
    path, info = load_owner_profile(tmp_path)
    assert path == folder/'owner.npy' and info['sha256'] == config['profile_sha256']
    assert info['source_sha256'] == 'a'*64 and info['holdout_count'] == 12
    assert info['live_microphone_acceptance'] == 'requires_user_trial'


@pytest.mark.parametrize('target', ['owner.npy', 'validation.json'])
def test_tampered_files_fail_closed_without_legacy_fallback(tmp_path, target):
    folder, _, _ = build(tmp_path)
    (folder/target).write_bytes(b'tampered')
    with pytest.raises(ValueError, match='voice_owner_profile_invalid'):
        load_owner_profile(tmp_path)


@pytest.mark.parametrize('field,value', [('schema', True), ('enrollment_id', '../outside'),
    ('source_sha256', 'X'*64), ('model', 'other-model'), ('unexpected', 'ignored')])
def test_bad_selection_schema_or_paths_rejected(tmp_path, field, value):
    folder, validation, config = build(tmp_path)
    config[field] = value
    save(folder, validation, config)
    with pytest.raises(ValueError):
        load_owner_profile(tmp_path)


@pytest.mark.parametrize('field,value', [('owner_confirmed', False), ('owner_confirmed', 1),
    ('normal_threshold', .2), ('barge_threshold', .3), ('source_preserved', False),
    ('legacy_preserved', False), ('negative_control_passed', False), ('holdout_count', 5),
    ('holdout_passed', 11), ('source_sha256', 'b'*64)])
def test_missing_consent_failed_holdout_or_lowered_threshold_rejected(tmp_path, field, value):
    folder, validation, config = build(tmp_path)
    validation[field] = value
    save(folder, validation, config)
    with pytest.raises(ValueError):
        load_owner_profile(tmp_path)


@pytest.mark.parametrize('kind', ['nan', 'zero', 'shape', 'integer'])
def test_invalid_embedding_rejected_even_if_hash_matches(tmp_path, kind):
    vector = {'nan': np.full(192, np.nan, dtype=np.float32),
              'zero': np.zeros(192, dtype=np.float32),
              'shape': np.ones(193, dtype=np.float32),
              'integer': np.ones(192, dtype=np.int32)}[kind]
    build(tmp_path, vector=vector)
    with pytest.raises(ValueError):
        load_owner_profile(tmp_path)


def test_duplicate_json_keys_and_missing_evidence_do_not_fallback(tmp_path):
    folder, _, _ = build(tmp_path)
    pointer = folder.parent/'active.json'
    pointer.write_text('{"schema":1,"schema":1}', encoding='utf-8')
    with pytest.raises(ValueError):
        load_owner_profile(tmp_path)
    pointer.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError):
        load_owner_profile(tmp_path)


def test_changed_profile_is_refused_before_opening_audio(monkeypatch):
    from types import SimpleNamespace
    from agent_service import voice_realtime as realtime
    runtime = object.__new__(realtime.AudioRuntime)
    runtime.device = {'input_id': 1}
    runtime.mode, runtime.mode_info = 'owner', {}
    runtime.owner_info = {'sha256': 'before'}
    opened = []
    runtime.player = SimpleNamespace(start=lambda: opened.append(True))
    monkeypatch.setattr(realtime, 'device_info', lambda: runtime.device)
    monkeypatch.setattr(realtime, 'read_interaction', lambda: ('owner', {}))
    monkeypatch.setattr(realtime, 'load_owner_profile', lambda: (None, {'sha256': 'after'}))
    with pytest.raises(ValueError, match='voice_realtime_owner_changed'):
        runtime.start('test')
    assert opened == []


def test_changed_profile_during_local_warmup_is_refused(monkeypatch):
    from types import SimpleNamespace
    from agent_service import voice_realtime as realtime
    runtime = object.__new__(realtime.AudioRuntime)
    runtime.mode, runtime.mode_info = 'owner', {}
    runtime.owner_info = {'sha256': 'before'}
    runtime.admission = SimpleNamespace(start=lambda: None, _model=object(), _voiceprint_embedding=object())
    monkeypatch.setattr(realtime, 'read_interaction', lambda: ('owner', {}))
    monkeypatch.setattr(realtime, 'load_owner_profile', lambda: (None, {'sha256': 'after'}))
    with pytest.raises(ValueError, match='voice_realtime_owner_changed'):
        runtime.prepare()
