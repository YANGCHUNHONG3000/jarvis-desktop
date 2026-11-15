"""Explicit, immutable registration of complete Office action batch outputs."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from . import office_action_batch as batch
from .computer import ROOT, digest, read_record, safe_root, write_new

BASE = ROOT / 'data' / 'office_action_sources'
_SHA = re.compile(r'[0-9a-f]{64}\Z')


def _require(ok, code):
    if not ok:
        raise ValueError(code)


def _backend():
    from .office_action_native import NativeBackend
    return NativeBackend(pilot=False)


def register(batch_root, *, registry=None, expected_records=None):
    """Register a complete batch; return its exact output references in slot order."""
    root = safe_root(batch_root)
    view = batch.inspect(root, _backend())
    _require(view['state'] == 'complete', 'office_action_source_incomplete')
    outputs = deepcopy(view['outputs'])
    if expected_records is not None:
        _require([{'path': item['path'], 'sha256': item['sha256']} for item in outputs] == list(expected_records),
                 'office_action_source_batch_mismatch')
    origin = batch.capture_origin(root, outputs, _backend())
    record = {'schema':1, 'batch_root':str(root), 'manifest_sha256':view['manifest_sha256'],
              'outputs':outputs, 'origin':origin}
    registry = safe_root(BASE if registry is None else registry)
    registry.mkdir(parents=True, exist_ok=True)
    identity = digest({'batch_root':str(root), 'manifest_sha256':view['manifest_sha256']})
    path = registry / ('action-source-' + identity + '.json')
    if path.exists():
        _require(read_record(path) == record, 'office_action_source_registration_changed')
    else:
        write_new(path, record)
    _require(path.read_bytes() == json.dumps(record, ensure_ascii=False).encode('utf-8'), 'office_action_source_registration_changed')
    refs = _references(path, record)
    return [_register_index(ref, registry) for ref in refs]


def _references(path, record):
    record_sha = sha256(path.read_bytes()).hexdigest()
    return [{'version':1, 'kind':'office_action', 'artifact':item['path'], 'sha256':item['sha256'],
             'registration':str(path), 'registration_sha256':record_sha} for item in record['outputs']]


def _index_path(artifact, sha, registry):
    _require(type(artifact) is str and Path(artifact).is_absolute() and type(sha) is str and _SHA.fullmatch(sha),
             'office_action_source_reference_invalid')
    key = digest({'artifact':str(safe_root(artifact)), 'sha256':sha})
    return safe_root(registry) / ('action-index-' + key + '.json')


def _register_index(ref, registry):
    path = _index_path(ref['artifact'], ref['sha256'], registry)
    if not path.exists():
        write_new(path, {'schema':1, 'reference':ref})
    return lookup(ref['artifact'], ref['sha256'], registry=registry)


def lookup(artifact, expected_sha256, *, registry=None):
    """Look up one explicit, already registered output without scanning."""
    registry = BASE if registry is None else registry
    path = _index_path(str(artifact), expected_sha256, registry)
    record = read_record(path)
    _require(type(record) is dict and set(record) == {'schema', 'reference'} and record['schema'] == 1
             and path.read_bytes() == json.dumps(record, ensure_ascii=False).encode('utf-8'), 'office_action_source_index_changed')
    ref = verify_reference(record['reference'])
    _require(safe_root(ref['registration']).parent == safe_root(registry)
             and ref['artifact'] == str(safe_root(artifact)) and ref['sha256'] == expected_sha256,
             'office_action_source_index_changed')
    return ref


def verify_indexed_reference(ref):
    registry = safe_root(ref['registration']).parent
    _require(lookup(ref['artifact'], ref['sha256'], registry=registry) == ref, 'office_action_source_index_changed')
    return deepcopy(ref)


def verify_reference(ref):
    _require(type(ref) is dict and set(ref) == {'version','kind','artifact','sha256','registration','registration_sha256'}
             and ref['version'] == 1 and ref['kind'] == 'office_action', 'office_action_source_reference_invalid')
    _require(type(ref['artifact']) is str and Path(ref['artifact']).is_absolute() and type(ref['sha256']) is str
             and _SHA.fullmatch(ref['sha256']) and type(ref['registration']) is str
             and Path(ref['registration']).is_absolute() and type(ref['registration_sha256']) is str
             and _SHA.fullmatch(ref['registration_sha256']), 'office_action_source_reference_invalid')
    path = safe_root(ref['registration'])
    _require(re.fullmatch(r'action-source-[0-9a-f]{64}\.json', path.name), 'office_action_source_reference_invalid')
    record = read_record(path)
    _require(type(record) is dict and set(record) == {'schema','batch_root','manifest_sha256','outputs','origin'}
             and record['schema'] == 1 and sha256(path.read_bytes()).hexdigest() == ref['registration_sha256']
             and path.read_bytes() == json.dumps(record, ensure_ascii=False).encode('utf-8'), 'office_action_source_registration_changed')
    _require(type(record['batch_root']) is str and safe_root(record['batch_root']) == Path(record['batch_root'])
             and type(record['manifest_sha256']) is str and _SHA.fullmatch(record['manifest_sha256']), 'office_action_source_registration_changed')
    identity = digest({'batch_root':record['batch_root'], 'manifest_sha256':record['manifest_sha256']})
    _require(path.name == 'action-source-' + identity + '.json', 'office_action_source_registration_changed')
    view = batch.inspect(record['batch_root'], _backend())
    _require(view['state'] == 'complete' and view['manifest_sha256'] == record['manifest_sha256']
             and view['outputs'] == record['outputs'], 'office_action_source_batch_changed')
    batch._validate_origin(record['origin'], record['outputs'])
    _require(record['origin']['root'] == record['batch_root'] and ref in _references(path, record), 'office_action_source_reference_changed')
    return deepcopy(ref)
