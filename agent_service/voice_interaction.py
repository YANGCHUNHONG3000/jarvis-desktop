"""Explicit local interaction choice; owner verification remains the default."""
from hashlib import sha256
import json
from pathlib import Path

from .voice_cloud import ROOT, VoiceCloudError

from .voice_paths import data_path
INTERACTION = data_path('voice_realtime-interaction.json')


def read_interaction(path=INTERACTION):
    path = Path(path)
    if not path.exists():
        return 'owner', {'mode': 'owner', 'identity_verification': True, 'config_sha256': None}
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError()
            value[key] = item
        return value
    try:
        with path.open('rb') as source:
            data = source.read(4097)
        if not 0 < len(data) <= 4096:
            raise ValueError()
        config = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
        if (type(config) is not dict or set(config) != {'schema', 'mode', 'user_selected', 'headphones_confirmed'}
                or type(config['schema']) is not int or config['schema'] != 1
                or config['mode'] not in ('owner', 'headphones')
                or config['user_selected'] is not True
                or type(config['headphones_confirmed']) is not bool
                or config['headphones_confirmed'] != (config['mode'] == 'headphones')):
            raise ValueError()
    except (ValueError, OSError, UnicodeError):
        raise VoiceCloudError('voice_interaction_config_invalid') from None
    mode = config['mode']
    return mode, {'mode': mode, 'identity_verification': mode == 'owner',
                  'config_sha256': sha256(data).hexdigest()}
