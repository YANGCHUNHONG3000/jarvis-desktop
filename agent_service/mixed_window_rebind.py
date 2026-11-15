"""Local, explicitly reviewed replacement of a closed mixed-task window.

Titles are display data. Native identities, observations and immutable ancestors
are the evidence; completed operations never enter the replacement child goal.
"""
from contextlib import contextmanager, nullcontext, ExitStack
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256
import re

from .computer import ComputerError, digest, safe_root
from . import windows_task as task

_PARENT = ContextVar('mixed_rebind_parent', default=None)
_CHILD = ContextVar('mixed_rebind_child', default=frozenset())


def require(ok, code='mixed_window_rebind_evidence_changed'):
    if not ok:
        raise ComputerError(code)


def _mixed():
    from . import mixed_tasks
    return mixed_tasks


def _load(path):
    return task._load(path)[0]


def _backend(config, backend=None):
    from .windows_access import backend_for_binding
    result = backend if backend is not None else backend_for_binding(config['provider_binding'])
    require(result.provider_binding == config['provider_binding'], 'mixed_provider_binding_changed')
    return result


def _paths(root, index):
    base = root / 'window-rebind'
    paths = sorted(base.glob(f'step-{index}-*')) if base.exists() else []
    require(len(paths) <= 4 and paths == [base / f'step-{index}-{i}' for i in range(1, len(paths)+1)])
    require(all(path.is_dir() and (path / 'proposal.json').is_file() for path in paths))
    return paths


def _snapshot(root):
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob('*')) if p.is_file() and p.name != 'owner.lock'}


def _verify_snapshot(root, value):
    require(type(value) is dict and bool(value))
    for name, checksum in value.items():
        require(type(name) is str and not name.startswith(('/', '\\')) and '..' not in name.split('/'))
        path = safe_root(root / name)
        require(path.is_relative_to(root) and path.is_file()
                and sha256(path.read_bytes()).hexdigest() == checksum)


def _mandatory_snapshot(root, index, prefix, source):
    # These paths are known independently of the proposal's own inventory list.
    # Later version files are allowed to be added, old boundary files are not.
    paths = {root / name for name in ('manifest.json', 'split.json', 'approval.json')}
    paths.update(p for p in root.glob('split*') if p.is_file())
    for number in range(index):
        paths.update(p for p in root.glob(f'step-{number}-*') if p.is_file())
    for suffix in ('-intent.json', '-response.json', '-plan.json'):
        path = root / (prefix + suffix)
        if path.exists():
            paths.add(path)
    record = root / 'windows-planning' / prefix
    paths.update(p for p in record.rglob('*') if p.is_file())
    if source.get('binding'):
        path = root / f'step-{index}-dispatch-{source["binding"]["plan_sha256"]}.json'
        if path.exists():
            paths.add(path)
    return {path.relative_to(root).as_posix() for path in paths}


def _ordinary(goal):
    from .windows_visual_proposal import reviewed_goal
    require(not any(reviewed_goal(c['selector']) for c in goal['conditions']),
            'mixed_windows_special_stage_required')


def _same_application(old, new):
    from .windows_access import _kind
    return (type(old) is dict and type(new) is dict and task._IDENTITY.issubset(new)
            and _kind(old) in {'explorer', 'wps'} and _kind(old) == _kind(new)
            and all(old[key] == new[key] for key in ('image', 'class_name', 'profile')))


def _observation(value, window):
    from .windows_access import _kind
    task._observation(value, window)
    require(value.get('scope') == 'visible_controls' and value.get('application') == _kind(window))
    return value


def _native(backend, old, new, *, stop):
    require(not stop(), 'mixed_cancelled')
    require(backend.window_presence(old, stop=stop) is False, 'mixed_window_rebind_old_still_exists')
    windows = backend.list_windows(stop=stop)
    require(type(windows) is list and type(new) is dict and all(type(w) is dict for w in windows)
            and sum(task.same_identity(new, w) for w in windows) == 1,
            'mixed_window_rebind_new_not_enumerated')
    require(_same_application(old, new) and not task.same_identity(old, new)
            and old['hwnd'] != new['hwnd'], 'mixed_window_rebind_application_changed')
    # Validate all identity fields using the existing goal validator.
    task.validate_goal({'schema': 1, 'instruction': 'Review replacement window', 'max_steps': 1,
        'conditions': [{'id': 'identity', 'window': new,
            'selector': {'type': 'Button', 'name': 'identity', 'automation_id': ''},
            'state': 'selected', 'value': True, 'retain': True}]})
    observed = _observation(backend.observe(new, stop=stop), new)
    require(not stop(), 'mixed_cancelled')
    # Re-enumerate after observing; a reused HWND is never proof of disappearance.
    require(backend.window_presence(old, stop=stop) is False, 'mixed_window_rebind_old_still_exists')
    require(sum(task.same_identity(new, w) for w in backend.list_windows(stop=stop)) == 1,
            'mixed_window_rebind_new_not_enumerated')
    return observed


def _remap(conditions, old, new):
    rows = deepcopy(conditions)
    for row in rows:
        if task.same_identity(row['window'], old):
            row['window'] = deepcopy(new)
    return rows


def _readonly(conditions, backend, *, stop):
    observations = []
    for condition in conditions:
        observed = _observation(backend.observe(condition['window'], stop=stop), condition['window'])
        require(task.satisfied(observed, condition), 'mixed_window_rebind_completed_not_satisfied')
        observations.append(observed)
    return observations


def _verify_readonly(conditions, observations):
    require(type(observations) is list and len(observations) == len(conditions))
    for condition, observed in zip(conditions, observations):
        require(task.satisfied(_observation(observed, condition['window']), condition))


def _verify_targets(goal, observations):
    conditions = goal['conditions'] if goal else []
    require(type(observations) is list and len(observations) == len(conditions))
    for condition, observed in zip(conditions, observations):
        observed = _observation(observed, condition['window'])
        try:
            target = task.locate(observed, condition['selector'])
        except ComputerError:
            raise ComputerError('mixed_window_rebind_target_unavailable') from None
        require(target is not None and target.get('enabled') is True,
                'mixed_window_rebind_target_unavailable')


def _targets(goal, backend, *, stop):
    observations = [_observation(backend.observe(c['window'], stop=stop), c['window'])
                    for c in goal['conditions']] if goal else []
    _verify_targets(goal, observations)
    return observations


def _budget(root, index, binding, *, limit=None):
    """Count the first goal's allowance once across unique immutable children.

    A legacy child may have inherited a reset allowance. Its limit is therefore
    never the authority: only the first source goal and actual journal actions
    determine what remains.
    """
    bindings = []
    for path in _paths(root, index)[:limit]:
        source = _load(path / 'proposal.json')['source']['binding']
        if source:
            bindings.append(source)
    if binding:
        bindings.append(binding)
    maximum, used, seen = None, 0, set()
    for current in bindings:
        child = safe_root(current['task_root'])
        if child in seen:
            continue
        seen.add(child)
        scan = task._scan(child)
        require(scan['goal'] == current['plan'] and not scan['uncertain'] and not scan['unsealed_effects'],
                'mixed_window_rebind_unknown_no_replay')
        if maximum is None:
            maximum = scan['goal']['max_steps']
        used += scan['actions']
    require(maximum is None or used <= maximum, 'mixed_window_rebind_action_limit')
    return maximum, used


def _source(root, config, view):
    require(view.get('current_step', {}).get('kind') == 'windows', 'mixed_window_rebind_unavailable')
    require(view['state'] in {'ready', 'planning_pending', 'preview', 'paused', 'stopped', 'failed',
                              'observation_blocked', 'clarification', 'window_rebind_review'},
            'mixed_window_rebind_unknown_no_replay')
    binding = view.get('current')
    require(binding is not None or not (view.get('window_rebind') and view['window_rebind']['approved']
            and view['window_rebind']['remaining_goal']), 'mixed_window_rebind_recovery_required')
    if binding:
        binding = {key: value for key, value in binding.items() if key != 'summary'}
        scan = task._scan(safe_root(binding['task_root']))
        require(not scan['uncertain'] and not scan['unsealed_effects'], 'mixed_window_rebind_unknown_no_replay')
        summary = task._summary(safe_root(binding['task_root']), scan)
        require(summary['state'] in {'ready', 'paused', 'stopped', 'failed'} and summary['remaining'],
                'mixed_window_rebind_unknown_no_replay')
        _ordinary(binding['plan'])
        maximum, used = _budget(root, view['current_index'], binding)
        require(maximum is not None and maximum > used, 'mixed_window_rebind_action_limit')
        return {'binding': binding, 'child_sha256': task._inventory(safe_root(binding['task_root'])),
                'completed_ids': scan['completed'], 'actions': scan['actions']}
    prefix = view['active_prefix']
    record = root / 'windows-planning' / prefix
    if view['state'] == 'planning_pending':
        require((record / 'unavailable.json').exists(), 'mixed_window_rebind_unknown_no_replay')
        expected = {'windows': [view['windows'][int(w[1:])-1] for w in view['current_step']['window_ids']],
                    'provider_binding': config['provider_binding'], 'code': 'window_unavailable'}
        value = _load(record / 'unavailable.json')
        require(set(value) == set(expected) | {'observations'}
                and all(value[key] == val for key, val in expected.items())
                and type(value['observations']) is list and len(value['observations']) < len(value['windows']))
        for observation, window in zip(value['observations'], value['windows']):
            _observation(observation, window)
        require(not any((record / name).exists() for name in
                ('request.json', 'response.json', 'outcome.json', 'child-intent.json')))
    return {'binding': None, 'child_sha256': None, 'completed_ids': [], 'actions': 0}


def _source_documents(root, prefix, source, step, windows):
    from . import mixed_wps_documents as docs, mixed_windows_planning as planning
    allowed = [windows[int(w[1:])-1] for w in step['window_ids']]
    binding = source['binding']
    rows = binding.get('windows_documents', []) if binding else planning.documents(
        planning.record_path(root, prefix), allowed, required=True)
    return docs.verify(rows, allowed)


def _validate(root, config, value, *, index, step, records, split_sha, previous, windows, prefix,
              carried_conditions, carried_ids):
    fields = {'schema', 'index', 'step', 'records', 'split_sha256', 'manifest_sha256', 'previous_sha256',
              'source_prefix', 'prefix', 'window_id', 'old_window', 'new_window', 'windows',
              'source', 'parent_inventory', 'enumerated', 'observation', 'completed_conditions',
              'remaining_goal', 'created', 'completed_ids'}
    require(type(value) is dict and type(value.get('schema')) is int
            and value['schema'] in (1, 2, 3)
            and set(value) == (fields | {'remaining_observations', 'documents'} if value['schema'] == 3 else
                              fields | {'remaining_observations'} if value['schema'] == 2 else fields)
            and value['index'] == index and value['step'] == step and value['records'] == records
            and value['split_sha256'] == split_sha and value['manifest_sha256'] == digest(config)
            and value['previous_sha256'] == previous and value['source_prefix'] == prefix
            and value['window_id'] in step['window_ids'])
    _verify_snapshot(root, value['parent_inventory'])
    slot = int(value['window_id'][1:])-1
    old, new = value['old_window'], value['new_window']
    require(old == windows[slot] and _same_application(old, new) and old['hwnd'] != new['hwnd']
            and type(value['enumerated']) is list and all(type(w) is dict for w in value['enumerated'])
            and sum(task.same_identity(new, w) for w in value['enumerated']) == 1)
    expected_windows = deepcopy(windows)
    expected_windows[slot] = new
    require(value['windows'] == expected_windows and not any(task.same_identity(new, w)
            for number, w in enumerate(windows) if number != slot))
    _observation(value['observation'], new)
    source = value['source']
    source_fields = {'binding', 'child_sha256', 'completed_ids'}
    require(type(source) is dict and set(source) == (
        source_fields | {'actions'} if value['schema'] >= 2 else source_fields))
    binding = source['binding']
    if value['schema'] == 3:
        from . import mixed_wps_documents as docs
        rows = _source_documents(root, prefix, source, step, windows)
        require(docs.is_wps(old))
        docs.remap(rows, old, new, value['documents'])
    if binding:
        require(task._inventory(safe_root(binding['task_root'])) == source['child_sha256'])
        summary = _mixed()._child(binding)
        scan = task._scan(safe_root(binding['task_root']))
        if value['schema'] >= 2:
            require(type(source['actions']) is int and source['actions'] == scan['actions'])
        require(summary['state'] in {'ready', 'paused', 'stopped', 'failed'}
                and summary['completed'] == source['completed_ids'] and not summary.get('unsealed_effect'))
        conditions = _remap(binding['plan']['conditions'], old, new)
        complete = (_remap(carried_conditions, old, new)
                    + [c for c in conditions if c['id'] in source['completed_ids'] and c['retain']])
        remaining = [c for c in conditions if c['id'] not in source['completed_ids']]
        goal = {**binding['plan'], 'conditions': remaining}
        if value['schema'] >= 2:
            maximum, used = _budget(root, index, binding, limit=int(value['prefix'].rsplit('-', 1)[1]))
            require(maximum is not None and maximum > used, 'mixed_window_rebind_action_limit')
            goal['max_steps'] = maximum - used
        require(value['completed_conditions'] == complete and bool(remaining)
                and value['completed_ids'] == carried_ids + source['completed_ids']
                and value['remaining_goal'] == goal)
        _ordinary(value['remaining_goal'])
        task.validate_goal(value['remaining_goal'])
    else:
        empty = {'binding': None, 'child_sha256': None, 'completed_ids': []}
        if value['schema'] >= 2:
            empty['actions'] = 0
        require(source == empty
                and value['completed_conditions'] == _remap(carried_conditions, old, new)
                and value['completed_ids'] == carried_ids and value['remaining_goal'] is None)
    if value['schema'] >= 2:
        _verify_targets(value['remaining_goal'], value['remaining_observations'])
    require(_mandatory_snapshot(root, index, prefix, source).issubset(value['parent_inventory']))
    intent_path, plan_path = root / (prefix + '-intent.json'), root / (prefix + '-plan.json')
    mixed = _mixed()
    allowed = [windows[int(w[1:])-1] for w in step['window_ids']]
    if intent_path.exists():
        intent = _load(intent_path)
        mixed._check_intent(intent, index, split_sha, step, records)
    if binding:
        require(intent_path.exists() and plan_path.exists() and _load(plan_path) == binding
                and binding['index'] == index and binding['kind'] == 'windows'
                and binding['split_sha256'] == split_sha and binding['input_records'] == records
                and binding['source_ids'] == [] and binding['session_root'] is None
                and binding['previous_sha256'] is None and binding['provider_binding'] == config['provider_binding']
                and binding['plan']['instruction'] == step['instruction']
                and all(any(task.same_identity(c['window'], w) for w in allowed)
                        for c in binding['plan']['conditions']))
        claim = root / f'step-{index}-dispatch-{binding["plan_sha256"]}.json'
        require(not claim.exists() or summary['state'] != 'ready', 'mixed_window_rebind_unknown_no_replay')
        if claim.exists():
            require(_load(claim) == {'binding_sha256': digest(binding)})
        if 'windows_planning_schema' in intent:
            from . import mixed_windows_planning as planning
            record = planning.record_path(root, prefix)
            require(binding.get('windows_planning_record') == str(record)
                    and binding.get('windows_planning_sha256') == task._inventory(record))
            outcome = planning.verify(record, step['instruction'], allowed, config['provider_binding'],
                                      schema=intent['windows_planning_schema'])
            require(outcome['plan'] == binding['plan']
                    and _load(root / (prefix + '-response.json')) == outcome
                    and _load(record / 'child-intent.json') == {'plan_sha256': digest(binding['plan'])})
    else:
        require(not plan_path.exists())
        record = root / 'windows-planning' / prefix
        require(not (record / 'child-intent.json').exists())
        if intent_path.exists():
            if (record / 'unavailable.json').exists():
                require(set(p.name for p in record.iterdir()) == {'unavailable.json'})
                unavailable = _load(record / 'unavailable.json')
                require(set(unavailable) == {'windows', 'provider_binding', 'code', 'observations'}
                        and unavailable['windows'] == allowed
                        and unavailable['provider_binding'] == config['provider_binding']
                        and unavailable['code'] == 'window_unavailable'
                        and type(unavailable['observations']) is list
                        and len(unavailable['observations']) < len(allowed))
                for observed, window in zip(unavailable['observations'], allowed):
                    _observation(observed, window)
            elif (record / 'blocked.json').exists():
                mixed._observation_rejection(root, prefix, index, step, records, split_sha,
                    {**config, 'windows': windows})
            else:
                mixed._rejection(root, prefix, index, step, records, split_sha,
                    {**config, 'windows': windows})


def resolve(root, index, step, records, split_sha, config, prefix):
    """Validate every old version, returning only an explicitly approved mapping."""
    windows, previous, info = deepcopy(config['windows']), None, None
    carried_conditions, carried_ids = [], []
    for number, path in enumerate(_paths(root, index), 1):
        value = _load(path / 'proposal.json')
        if info and info['approved'] and info['remaining_goal']:
            require(value.get('source', {}).get('binding') is not None)
        _validate(root, config, value, index=index, step=step, records=records, split_sha=split_sha,
                  previous=previous, windows=windows, prefix=prefix,
                  carried_conditions=carried_conditions, carried_ids=carried_ids)
        require(value['prefix'] == f'step-{index}-rebind-{number}')
        if info and info['approved'] and value['source']['binding']:
            verify_binding(root, index, value['source']['binding'], info)
        checksum = digest(value)
        approved = (path / 'approval.json').exists()
        info = {**deepcopy(value), 'proposal_sha256': checksum, 'approved': approved, 'record': str(path),
                'inherited_completed_conditions': deepcopy(carried_conditions),
                'inherited_completed_ids': deepcopy(carried_ids),
                'remaining_ids': [c['id'] for c in value['remaining_goal']['conditions']]
                    if value['remaining_goal'] else [],
                'mode': 'remaining_goal' if value['remaining_goal'] else 'planning'}
        if approved:
            approval = _load(path / 'approval.json')
            approval_fields = {'proposal_sha256', 'observation', 'completed_observations'}
            require(set(approval) == (approval_fields | {'remaining_observations', 'document'}
                    if value['schema'] == 3 else approval_fields | {'remaining_observations'}
                    if value['schema'] >= 2 else approval_fields)
                    and approval['proposal_sha256'] == checksum)
            _observation(approval['observation'], value['new_window'])
            _verify_readonly(value['completed_conditions'], approval['completed_observations'])
            if value['schema'] >= 2:
                _verify_targets(value['remaining_goal'], approval['remaining_observations'])
            if value['schema'] == 3:
                from . import mixed_wps_documents as docs
                docs.verify_replacement({'old': value['documents']['old'], 'new': approval['document']},
                                        value['old_window'], value['new_window'])
            windows, prefix = deepcopy(value['windows']), value['prefix']
            carried_conditions, carried_ids = deepcopy(value['completed_conditions']), deepcopy(value['completed_ids'])
        previous = checksum
    return windows, prefix, info


def candidates(root, backend=None, stop=lambda: False):
    mixed = _mixed()
    root = safe_root(root)
    with mixed._owner(root):
        root, config = mixed._config(root)
        view = mixed._view(root, config)
        _source(root, config, view)
        backend = _backend(config, backend)
        rows = backend.list_windows(stop=stop)
        return [{'window_id': wid, 'old_window': view['windows'][int(wid[1:])-1],
                 'candidates': [w for w in rows if _same_application(view['windows'][int(wid[1:])-1], w)
                     and w['hwnd'] != view['windows'][int(wid[1:])-1]['hwnd']]}
                for wid in view['current_step']['window_ids']]


def propose(root, window_id, new_window, *, backend=None, stop=lambda: False):
    import time
    mixed = _mixed()
    root = safe_root(root)
    with mixed._owner(root):
        root, config = mixed._config(root)
        view = mixed._view(root, config)
        paths = _paths(root, view['current_index'])
        require(len(paths) < 4, 'mixed_window_rebind_limit')
        source = _source(root, config, view)
        require(window_id in view['current_step']['window_ids'], 'mixed_window_rebind_window_invalid')
        backend = _backend(config, backend)
        old = view['windows'][int(window_id[1:])-1]
        require(not any(task.same_identity(new_window, w) for slot, w in enumerate(view['windows'])
                if slot != int(window_id[1:])-1), 'mixed_window_rebind_window_duplicate')
        observation = _native(backend, old, new_window, stop=stop)
        from . import mixed_wps_documents as docs
        document_pair = None
        if docs.is_wps(old):
            rows = _source_documents(root, view['active_prefix'], source, view['current_step'], view['windows'])
            document_pair = docs.replacement(rows, old, new_window, backend, stop=stop)
        conditions = _remap(source['binding']['plan']['conditions'], old, new_window) if source['binding'] else []
        prior = view.get('window_rebind')
        carried_conditions = (prior['completed_conditions'] if prior['approved'] else
                              prior['inherited_completed_conditions']) if prior else []
        carried_ids = (prior['completed_ids'] if prior['approved'] else
                       prior['inherited_completed_ids']) if prior else []
        completed = (_remap(carried_conditions, old, new_window)
                     + [c for c in conditions if c['id'] in source['completed_ids'] and c['retain']])
        _readonly(completed, backend, stop=stop)
        windows = deepcopy(view['windows'])
        windows[int(window_id[1:])-1] = deepcopy(new_window)
        index, number = view['current_index'], len(paths)+1
        remaining_goal = None
        if source['binding']:
            maximum, used = _budget(root, index, source['binding'])
            require(maximum is not None and maximum > used, 'mixed_window_rebind_action_limit')
            remaining_goal = {**source['binding']['plan'], 'max_steps': maximum - used,
                'conditions': [c for c in conditions if c['id'] not in source['completed_ids']]}
        remaining_observations = _targets(remaining_goal, backend, stop=stop)
        value = {'schema': 2, 'index': index, 'step': view['current_step'], 'records': view['records'],
            'split_sha256': view['plan_sha256'], 'manifest_sha256': digest(config),
            'previous_sha256': digest(_load(paths[-1] / 'proposal.json')) if paths else None,
            'source_prefix': view['active_prefix'], 'prefix': f'step-{index}-rebind-{number}',
            'window_id': window_id, 'old_window': deepcopy(old), 'new_window': deepcopy(new_window),
            'windows': windows, 'source': source, 'parent_inventory': _snapshot(root),
            'enumerated': backend.list_windows(stop=stop), 'observation': observation,
            'completed_conditions': completed,
            'completed_ids': carried_ids + source['completed_ids'],
            'remaining_goal': remaining_goal,
            'remaining_observations': remaining_observations,
            'created': time.time()}
        if document_pair is not None:
            value.update(schema=3, documents=document_pair)
        path = root / 'window-rebind' / f'step-{index}-{number}'
        path.mkdir(parents=True, exist_ok=False)
        task._save(path / 'proposal.json', value)
        return mixed._view(root, config)


def _fresh(info, backend, *, stop):
    import time
    require(info['schema'] in (2, 3), 'mixed_window_rebind_legacy_readonly')
    from . import mixed_wps_documents as docs
    require(not docs.is_wps(info['old_window']) or info['schema'] == 3,
            'mixed_wps_document_original_required')
    require(type(info['created']) in (int, float) and 0 <= time.time()-info['created'] <= 1800,
            'mixed_window_rebind_approval_expired')
    root = safe_root(info['record']).parent.parent
    for path in _paths(root, info['index']):
        if (path / 'approval.json').exists():
            old = _load(path / 'proposal.json')['old_window']
            require(backend.window_presence(old, stop=stop) is False,
                    'mixed_window_rebind_old_still_exists')
    observation = _native(backend, info['old_window'], info['new_window'], stop=stop)
    if info['schema'] == 3:
        docs.verify_replacement(info['documents'], info['old_window'], info['new_window'])
        docs.recheck([{'window': info['new_window'], 'document': info['documents']['new']}],
                     backend, stop=stop)
    complete = _readonly(info['completed_conditions'], backend, stop=stop)
    return observation, complete, _targets(info['remaining_goal'], backend, stop=stop)


def approve(root, proposal_sha256, *, backend=None, stop=lambda: False):
    mixed = _mixed()
    root = safe_root(root)
    with mixed._owner(root):
        root, config = mixed._config(root)
        view = mixed._view(root, config)
        info = view.get('window_rebind')
        require(view['state'] == 'window_rebind_review' and info and not info['approved']
                and info['proposal_sha256'] == proposal_sha256, 'mixed_window_rebind_approval_required')
        backend = _backend(config, backend)
        observation, completed, remaining = _fresh(info, backend, stop=stop)
        from .computer import comparable
        require(comparable(observation) == comparable(info['observation']),
                'mixed_window_rebind_observation_changed')
        approval = {'proposal_sha256': proposal_sha256,
            'observation': observation, 'completed_observations': completed,
            'remaining_observations': remaining}
        if info['schema'] == 3:
            from . import mixed_wps_documents as docs
            fresh = docs._capture(backend, info['new_window'], stop=stop)
            docs.verify_replacement({'old': info['documents']['old'], 'new': fresh},
                                    info['old_window'], info['new_window'])
            approval['document'] = fresh
        task._save(safe_root(info['record']) / 'approval.json', approval)
        if info['remaining_goal']:
            _create_remaining(root, config, view, info)
        return mixed._view(root, config)


def _create_remaining(root, config, view, info):
    mixed = _mixed()
    require(info['schema'] in (2, 3), 'mixed_window_rebind_legacy_readonly')
    prefix, plan, index = info['prefix'], info['remaining_goal'], view['current_index']
    task._save(root / (prefix + '-intent.json'), {'index': index, 'split_sha256': view['plan_sha256'],
        'step': view['current_step'], 'records': view['records'], 'session_root': None})
    child = task.create(mixed.ROOT / 'data' / 'windows_tasks', plan,
        provider_binding=config['provider_binding'], stage_binding={'root': str(root), 'number': index+1})
    binding = {'index': index, 'kind': 'windows', 'split_sha256': view['plan_sha256'],
        'input_records': view['records'], 'source_ids': [], 'previous_sha256': None,
        'session_root': None, 'task_root': str(child), 'plan': plan, 'plan_sha256': digest(plan),
        'candidate': None, 'provider_binding': config['provider_binding'],
        'window_rebind_sha256': info['proposal_sha256']}
    from . import mixed_wps_documents as docs
    old_windows = deepcopy(info['windows'])
    old_windows[int(info['window_id'][1:])-1] = info['old_window']
    rows = _source_documents(root, info['source_prefix'], info['source'], info['step'], old_windows)
    binding['windows_documents'] = docs.remap(rows, info['old_window'], info['new_window'], info.get('documents'))
    task._save(root / (prefix + '-plan.json'), binding)


def verify_binding(root, index, binding, info):
    require(info and info['approved'] and binding.get('window_rebind_sha256') == info['proposal_sha256']
            and (info['remaining_goal'] is None or binding['plan'] == info['remaining_goal']))
    payload = _load(safe_root(binding['task_root']) / 'task.json')
    require(payload.get('stage_binding') == {'root': str(root), 'number': index+1})
    if info['schema'] == 3:
        from . import mixed_wps_documents as docs
        old_windows = deepcopy(info['windows'])
        old_windows[int(info['window_id'][1:])-1] = info['old_window']
        rows = _source_documents(root, info['source_prefix'], info['source'], info['step'], old_windows)
        expected = docs.remap(rows, info['old_window'], info['new_window'], info['documents'])
        actual = docs.verify(binding.get('windows_documents', []),
                             [info['windows'][int(w[1:])-1] for w in info['step']['window_ids']])
        require(len(actual) == len(expected) and all(a['window'] == e['window'] and
                docs.native.same_document(a['document'], e['document']) for a, e in zip(actual, expected)))


def is_locked_child(root):
    return safe_root(root) in _CHILD.get()


@contextmanager
def parent_execution(root):
    token = _PARENT.set(safe_root(root))
    try:
        yield
    finally:
        _PARENT.reset(token)


@contextmanager
def dispatch_guard(child, binding):
    """Called by the original task.run guard, including direct CLI execution."""
    mixed = _mixed()
    root, child = safe_root(binding['root']), safe_root(child)
    with nullcontext() if _PARENT.get() == root else mixed._owner(root):
      with ExitStack() as stack:
        # Hold every old child lease through the new dispatch. A concurrent CLI
        # cannot mutate an ancestor between inventory checking and the action.
        ancestors = set()
        for path in _paths(root, binding['number']-1):
            source = _load(path / 'proposal.json')['source']['binding']
            if source:
                ancestor = safe_root(source['task_root'])
                require(ancestor != child)
                ancestors.add(ancestor)
        for ancestor in sorted(ancestors):
            stack.enter_context(task._own(ancestor))
        token = _CHILD.set(frozenset({child, *ancestors}))
        try:
            root, config = mixed._config(root)
            view = mixed._view(root, config)
            current, info = view.get('current'), view.get('window_rebind')
            require((not info or info['approved']) and current and safe_root(current['task_root']) == child
                    and binding['number'] == view['current_index']+1,
                    'mixed_window_rebind_child_unbound')
            claim = root / f'step-{view["current_index"]}-dispatch-{current["plan_sha256"]}.json'
            concrete = {k: v for k, v in current.items() if k != 'summary'}
            require(claim.exists() and _load(claim) == {'binding_sha256': digest(concrete)},
                    'mixed_child_approval_required')
            backend = _backend(config)
            if info:
                _fresh(info, backend, stop=lambda: False)
            from . import mixed_wps_documents as docs
            documents = docs.verify(current.get('windows_documents', []),
                [view['windows'][int(w[1:])-1] for w in view['current_step']['window_ids']])
            docs.recheck(documents, backend, stop=lambda: False)
            with docs.execution(documents):
                yield
            scan = task._scan(child)
            if info and task._summary(child, scan)['state'] == 'verified':
                observations = _readonly(info['completed_conditions'], backend, stop=lambda: False)
                path = safe_root(info['record']) / 'completion.json'
                value = {'child_sha256': task._inventory(child), 'completed_observations': observations}
                if path.exists():
                    require(_load(path) == value)
                else:
                    task._save(path, value)
                # Rebuild all parent/ancestor proofs before returning control to
                # the mixed parent that may seal and move to the next step.
                mixed._view(root, config)
        finally:
            _CHILD.reset(token)


def verify_completion(info, binding):
    value = _load(safe_root(info['record']) / 'completion.json')
    require(value['child_sha256'] == task._inventory(safe_root(binding['task_root'])))
    _verify_readonly(info['completed_conditions'], value['completed_observations'])
    _budget(safe_root(info['record']).parent.parent, info['index'], binding)
