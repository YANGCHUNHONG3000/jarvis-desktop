"""Voice-only user profile paths. Desktop and legacy installations keep their paths."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def voice_home():
    value = os.environ.get('JARVIS_VOICE_HOME')
    if not value:
        return ROOT
    path = Path(value).expanduser()
    if not path.is_absolute() or str(path).startswith('\\\\'):
        raise ValueError('voice_profile_path_invalid')
    resolved = path.resolve()
    if str(resolved).startswith('\\\\'):
        raise ValueError('voice_profile_path_invalid')
    if resolved == ROOT:
        raise ValueError('voice_profile_conflicts_with_installation')
    return resolved


def isolated():
    return bool(os.environ.get('JARVIS_VOICE_HOME'))


def data_path(relative=''):
    return voice_home()/'data'/relative


def default_user_home():
    return Path(os.environ.get('LOCALAPPDATA', Path.home()/'AppData/Local'))/'Jarvis/Voice'


def model_permission():
    return data_path('agent_service/model-permission.json')
