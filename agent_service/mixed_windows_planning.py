"""Durable evidence around the existing Windows intent planner; no action engine."""
from .computer import ComputerError, digest, safe_root
from . import windows_intent, windows_task as task


def _require(ok):
    if not ok:
        raise ComputerError('mixed_windows_planning_evidence_changed')


def record_path(root, prefix):
    return root / 'windows-planning' / prefix


def _load(path):
    return task._load(path)[0]


def _policy(binding):
    from .windows_auto import PROVIDER_BINDING
    from .windows_access import AutoWindowsBackend
    _require(binding == PROVIDER_BINDING)
    return AutoWindowsBackend()


def _observations(record, windows):
    from .windows_access import _kind
    observations = _load(record / 'observations.json')
    _require(type(observations) is list and len(observations) == len(windows))
    for observation, window in zip(observations, windows):
        _require(type(observation) is dict and type(observation.get('window')) is dict
                 and task.same_identity(observation['window'], window)
                 and observation.get('scope') == 'visible_controls'
                 and observation.get('application') == _kind(window))
        if observation.get('blocked_reason'):
            _require(observation.get('truncated', False) is False)
            task._attention(observation, window)
        else:
            task._observation(observation, window)
    return observations


def documents(record, windows, *, required=False):
    from . import mixed_wps_documents as docs
    path = record / 'documents.json'
    if not path.exists():
        if required:
            return docs.verify([], windows)
        return []
    return docs.verify(_load(path), windows)


def verify(record, instruction, windows, binding, *, schema=None):
    from .windows_controls import find_option_policy
    saved = _load(safe_root(record) / 'request.json')
    with find_option_policy(saved.get('schema') == 3):
        return _verify(record, instruction, windows, binding, schema=schema)


def _verify(record, instruction, windows, binding, *, schema=None):
    """Rebuild candidates and allowed states locally without another observation."""
    record = safe_root(record)
    observations = _observations(record, windows)
    policy = _policy(binding)
    context, targets = windows_intent._context(instruction, observations, policy=policy)
    saved = _load(record / 'request.json')
    version = saved.get('schema')
    _require(type(version) is int and version in (1, 2, 3) and (schema is None or schema == version))
    request = {'schema': version, 'instruction': instruction, 'windows': windows,
               'provider_binding': binding, 'system_sha256': digest(windows_intent.SYSTEM),
               'observations_sha256': digest(observations), 'context': context, 'max_tokens': 1024}
    if version >= 2:
        request['documents_sha256'] = digest(documents(record, windows, required=True))
    else:
        _require(not (record / 'documents.json').exists())
    _require(saved == request)
    response = _load(record / 'response.json')
    if response == {'conditions': []}:
        plan, kind, reason = None, 'clarify', 'windows_intent_unsupported_or_ambiguous'
    else:
        plan = windows_intent._goal(instruction, response, targets, policy=policy)
        kind, reason = 'goal', None
    outcome = {'plan': plan, 'reason': reason,
               'windows_result': {'kind': kind, 'record': str(record)}}
    _require(_load(record / 'outcome.json') == outcome)
    return outcome


def rejection(root, prefix, instruction, windows, binding):
    record = record_path(root, prefix)
    outcome = verify(record, instruction, windows, binding)
    _require(outcome['plan'] is None and outcome['windows_result']['kind'] == 'clarify'
             and not (record / 'child-intent.json').exists())
    return outcome, {'planning_record': str(record), 'planning_sha256': task._inventory(record)}


def blocked(root, prefix, windows, binding):
    """Only an attested popup before the model boundary permits local recovery."""
    record = record_path(root, prefix)
    _policy(binding)
    observations = _observations(record, windows)
    attention = [task._attention(observation, window)
                 for observation, window in zip(observations, windows) if observation.get('blocked_reason')]
    _require(bool(attention) and _load(record / 'blocked.json') == {
        'provider_binding': binding, 'windows': windows,
        'observations_sha256': digest(observations), 'attention': attention})
    _require(not any((record / name).exists() for name in
                     ('request.json', 'response.json', 'outcome.json', 'child-intent.json')))
    return {'planning_record': str(record), 'planning_sha256': task._inventory(record)}, attention


def prepare(root, prefix, instruction, windows, binding, backend, client, stop):
    from .windows_controls import find_option_policy
    with find_option_policy(True):
        return _prepare(root, prefix, instruction, windows, binding, backend, client, stop)


def _prepare(root, prefix, instruction, windows, binding, backend, client, stop):
    """Record before calling the original planner; never retry a request."""
    record = record_path(root, prefix)
    _require(not record.exists() and backend.provider_binding == binding)
    record.mkdir(parents=True, exist_ok=False)
    observations = []
    try:
        for window in windows:
            observations.append(backend.observe(window, stop=stop))
    except ComputerError as exc:
        if str(exc) == 'window_unavailable':
            task._save(record / 'unavailable.json', {'windows': windows,
                'provider_binding': binding, 'code': 'window_unavailable',
                'observations': observations})
        raise
    task._save(record / 'observations.json', observations)
    _observations(record, windows)
    if any(observation.get('blocked_reason') for observation in observations):
        attention = [task._attention(observation, window)
                     for observation, window in zip(observations, windows) if observation.get('blocked_reason')]
        task._save(record / 'blocked.json', {'provider_binding': binding, 'windows': windows,
                   'observations_sha256': digest(observations), 'attention': attention})
        return None, record, 'blocked'

    from . import mixed_wps_documents as docs
    task._save(record / 'documents.json', docs.capture(backend, windows, stop=stop))

    class RecordingClient:
        def complete(self, system, context, **kwargs):
            expected, _ = windows_intent._context(instruction, observations, policy=backend)
            _require(system == windows_intent.SYSTEM and context == expected and kwargs == {'max_tokens': 1024})
            task._save(record / 'request.json', {'schema': 3, 'instruction': instruction, 'windows': windows,
                'provider_binding': binding, 'system_sha256': digest(system),
                'observations_sha256': digest(observations), 'context': context, 'max_tokens': 1024,
                'documents_sha256': digest(documents(record, windows, required=True))})
            response = client.complete(system, context, **kwargs)
            task._save(record / 'response.json', response)
            return response

    try:
        plan = windows_intent.propose(instruction, observations, RecordingClient(), stop=stop, policy=backend)
    except ComputerError as exc:
        if (str(exc) != 'windows_intent_unsupported_or_ambiguous'
                or not (record / 'response.json').exists()
                or _load(record / 'response.json') != {'conditions': []}):
            raise
        plan = None
    _require((record / 'request.json').exists() and (record / 'response.json').exists())
    outcome = {'plan': plan, 'reason': 'windows_intent_unsupported_or_ambiguous' if plan is None else None,
               'windows_result': {'kind': 'clarify' if plan is None else 'goal', 'record': str(record)}}
    task._save(record / 'outcome.json', outcome)
    task._save(root / (prefix + '-response.json'), outcome)
    _require(verify(record, instruction, windows, binding) == outcome)
    return plan, record, 'clarify' if plan is None else 'goal'
