"""Validated, local-only owner profile selection for the realtime companion."""
from hashlib import sha256
import io
import json
from pathlib import Path
import re

from .voice_cloud import ROOT, VoiceCloudError

MODEL = 'iic/speech_campplus_sv_zh-cn_16k-common'
HEX = re.compile(r'[0-9a-f]{64}')
ID = re.compile(r'[0-9a-f]{32}')


def _require(value):
    if not value:
        raise VoiceCloudError('voice_owner_profile_invalid')


def _json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result)
            result[key] = value
        return result
    try:
        value = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise VoiceCloudError('voice_owner_profile_invalid') from None
    _require(type(value) is dict)
    return value


def _read(path, limit):
    try:
        with path.open('rb') as stream:
            value = stream.read(limit+1)
    except OSError:
        raise VoiceCloudError('voice_owner_profile_missing') from None
    _require(0 < len(value) <= limit)
    return value


def load_owner_profile(root=None):
    """Return a checked profile path and evidence identity; never writes data."""
    import numpy as np
    from .voice_paths import voice_home
    root = Path(root if root is not None else voice_home()).resolve()
    base = root/'data/voice_owner'
    pointer = base/'active.json'
    if not pointer.exists():
        path = root/'voiceprints/admin.npy'
        data = _read(path, 4096)
        return path, {'kind': 'legacy_admin', 'sha256': sha256(data).hexdigest()}
    config_data = _read(pointer, 8192)
    config = _json(config_data)
    _require(set(config) == {'schema', 'enrollment_id', 'model', 'source_sha256',
        'profile_sha256', 'validation_sha256'})
    _require(type(config['schema']) is int and config['schema'] == 1 and config['model'] == MODEL)
    _require(type(config['enrollment_id']) is str and ID.fullmatch(config['enrollment_id']))
    for key in ['source_sha256', 'profile_sha256', 'validation_sha256']:
        _require(type(config[key]) is str and HEX.fullmatch(config[key]))
    folder = base/config['enrollment_id']
    # Also reject junctions/symlinks escaping this workspace-owned profile tree.
    _require(base.resolve() == root/'data/voice_owner')
    _require(folder.resolve() == folder)
    profile, receipt = folder/'owner.npy', folder/'validation.json'
    _require(profile.resolve() == profile and receipt.resolve() == receipt)
    data, validation_data = _read(profile, 4096), _read(receipt, 65536)
    _require(sha256(data).hexdigest() == config['profile_sha256'])
    _require(sha256(validation_data).hexdigest() == config['validation_sha256'])
    validation = _json(validation_data)
    for key, expected in [('schema', 1), ('enrollment_id', config['enrollment_id']),
            ('source_sha256', config['source_sha256']), ('model', MODEL),
            ('method', 'offline_confirmed_recording'), ('owner_confirmed', True),
            ('normal_threshold', .30), ('barge_threshold', .34),
            ('negative_control_passed', True), ('source_preserved', True), ('legacy_preserved', True)]:
        _require(type(validation.get(key)) is type(expected) and validation[key] == expected)
    count = validation.get('holdout_count')
    _require(type(count) is int and 6 <= count <= 1000)
    _require(type(validation.get('holdout_passed')) is int and validation['holdout_passed'] == count)
    try:
        vector = np.load(io.BytesIO(data), allow_pickle=False)
        _require(isinstance(vector, np.ndarray))
        _require(vector.dtype in (np.dtype('float32'), np.dtype('float64')) and vector.shape == (192,))
        _require(np.isfinite(vector).all() and float(np.linalg.norm(vector)) > 0)
    except (ValueError, TypeError, OSError):
        raise VoiceCloudError('voice_owner_profile_invalid') from None
    return profile, {'kind': 'confirmed_recording', 'enrollment_id': config['enrollment_id'],
        'sha256': config['profile_sha256'], 'source_sha256': config['source_sha256'],
        'validation_sha256': config['validation_sha256'], 'config_sha256': sha256(config_data).hexdigest(),
        'holdout_count': count, 'live_microphone_acceptance': 'requires_user_trial'}
