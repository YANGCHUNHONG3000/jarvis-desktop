"""Current-Windows-user DPAPI credentials; no plaintext fallback in BYOK profiles."""
import json
import os
from pathlib import Path
import uuid
from .voice_paths import voice_home, isolated
from .mail_credentials import _dpapi, _safe_path

NAMES = {'DEEPSEEK_API_KEY.txt':'deepseek', 'VOLC_API_KEY.txt':'doubao'}
ENTROPY = b'jarvis/voice-credentials/v1'


def _path():
    return voice_home()/'credentials/voice-keys.dpapi'


def load_keys():
    path = _path()
    _safe_path(path)
    try:
        encrypted = path.read_bytes()
        if not 0 < len(encrypted) <= 16384:
            raise ValueError()
        value = json.loads(_dpapi(encrypted, protect=False, entropy_bytes=ENTROPY))
        if type(value) is not dict or set(value) != {'deepseek', 'doubao'}:
            raise ValueError()
        for secret in value.values():
            if type(secret) is not str or not 20 <= len(secret) <= 4096 or any(c.isspace() for c in secret):
                raise ValueError()
        return value
    except (OSError, ValueError, UnicodeError):
        raise ValueError('voice_credentials_unavailable') from None


def save_keys(deepseek, doubao):
    if not isolated():
        raise ValueError('voice_profile_required')
    existing = load_keys() if _path().exists() and (not deepseek.strip() or not doubao.strip()) else {}
    value = {'deepseek':deepseek.strip() or existing.get('deepseek', ''),
             'doubao':doubao.strip() or existing.get('doubao', '')}
    for secret in value.values():
        if not 20 <= len(secret) <= 4096 or any(c.isspace() for c in secret):
            raise ValueError('voice_key_invalid')
    path = _path()
    _safe_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encrypted = _dpapi(json.dumps(value).encode(), protect=True, entropy_bytes=ENTROPY)
    temp = path.with_name(uuid.uuid4().hex+'.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()  # Only our own incomplete temporary ciphertext.


def read_key(path):
    if isolated() and Path(path).name in NAMES:
        return load_keys()[NAMES[Path(path).name]]
    return Path(path).read_text(encoding='utf-8-sig').strip()
