"""Registered Office information resources on the existing Windows task engine.

The model selects a discovered capability and a boolean, never a COM member.
Panel lifecycles expand locally and use the task engine's immutable prefix.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json
import re
import uuid

from .computer import ComputerError, digest, read_record, safe_root, write_new

TYPE = 'OfficeInformation'
ID = 'jarvis.office.information.v1'
OPTIONAL_DISCOVERY_REJECTIONS = frozenset({
    'office_information_application_unsupported', 'office_information_feature_unsupported',
    'office_information_document_unsaved', 'office_information_selection_not_collapsed',
    'office_information_signature_unavailable', 'office_information_getter_unavailable',
    'office_information_setter_unavailable',
    'office_information_workbook_scope_unsupported',
})


def provider_binding():
    root = Path(__file__).parent
    return {'provider': 'office-information-native', 'version': 2,
            'contract': 'registered-information-resources-v1',
            'implementation': {name: sha256((root / name).read_bytes()).hexdigest()
                for name in ('office_information.py', 'office_information_host.py',
                             'office_information_native.py')}}
REGISTRY = {
    'word.statistics': {'label': '字数统计：打开、读取实际统计并关闭原面板',
                        'phases': ('open', 'capture', 'close')},
    'excel.display_formulas': {'label': '显示公式：设置并读取当前工作簿窗口及工作表的实际状态',
                              'phases': ('set', 'readback')},
}


def is_goal(selector):
    return type(selector) is dict and selector.get('type') == TYPE and selector.get('automation_id') == ID


def _require(value):
    if not value:
        raise ComputerError('office_information_contract_invalid')


def _adapter_shape(value):
    names = {'office_information.py', 'office_information_host.py', 'office_information_native.py'}
    return (type(value) is dict and set(value) == {'provider', 'version', 'contract', 'implementation'}
            and value.get('provider') == 'office-information-native' and type(value.get('version')) is int
            and value['version'] in {1, 2} and value.get('contract') == 'registered-information-resources-v1'
            and type(value.get('implementation')) is dict and set(value['implementation']) == names
            and all(type(v) is str and re.fullmatch(r'[a-f0-9]{64}', v) is not None
                    for v in value['implementation'].values()))


def verify_candidate(item, *, current=False):
    _require(type(item) is dict and set(item) == {'window', 'label', 'source'})
    source = item['source']
    _require(type(source) is dict and set(source) == {'kind', 'capability_id', 'root', 'result_sha256', 'adapter'}
             and _adapter_shape(source.get('adapter')))
    if current and source['adapter'] != provider_binding():
        raise ComputerError('office_information_adapter_changed')
    capability = source['capability_id']
    _require(source['kind'] == 'office_information' and capability in REGISTRY
             and item['label'] == REGISTRY[capability]['label'])
    root = safe_root(source['root'])
    raw = read_record(root / 'native-result.json')
    request = read_record(root / 'native-request.json')
    _require(digest(raw) == source['result_sha256'] and raw.get('ok') is True
             and request == {'operation': 'discover', 'window': item['window']})
    proof = raw['result']
    _require(proof.get('window') == item['window'] and proof.get('effects') == 'none'
             and proof.get('adapter') == source['adapter']
             and capability in proof.get('registered', []) and type(proof.get('document')) is dict)
    if capability == 'word.statistics':
        _require(proof.get('scope', {}).get('kind') == 'whole_document'
                 and proof['scope'].get('selection', {}).get('collapsed') is True)
    elif source['adapter']['version'] >= 2:
        _require(type(proof.get('workbook_semantics')) is dict
                 and proof.get('semantic_snapshot_sha') == digest(proof['workbook_semantics']))
    return deepcopy(proof)


def assert_current_goal(goal):
    """Historical receipts remain readable; new observations/effects stay pinned."""
    for condition in goal['conditions']:
        if is_goal(condition['selector']):
            token, _ = decode(condition['selector'], condition['value'])
            verify_candidate(token['candidate'], current=True)


def current_goal(goal):
    for condition in goal['conditions']:
        if is_goal(condition['selector']):
            token, _ = decode(condition['selector'], condition['value'])
            if token['candidate']['source']['adapter'] != provider_binding():
                return False
    return True


def candidates_for(proof, root):
    result = read_record(Path(root) / 'native-result.json')
    _require(result == {'ok': True, 'result': proof} and proof.get('adapter') == provider_binding())
    return [{'window': deepcopy(proof['window']), 'label': REGISTRY[key]['label'],
             'source': {'kind': 'office_information', 'capability_id': key,
                        'root': str(Path(root).resolve()), 'result_sha256': digest(result),
                        'adapter': provider_binding()}}
            for key in proof.get('registered', []) if key in REGISTRY]


def conditions(item, desired=True, *, number=1):
    proof = verify_candidate(item)
    _require(type(desired) is bool)
    capability = item['source']['capability_id']
    _require(capability != 'word.statistics' or desired is True)
    phases = REGISTRY[capability]['phases']
    return [{'id': f'target_{number + index}', 'window': deepcopy(item['window']),
             'selector': {'type': TYPE, 'name': REGISTRY[capability]['label'], 'automation_id': ID},
             'state': 'value', 'retain': False,
             'value': json.dumps({'candidate': item, 'phase': phase, 'desired': desired},
                                 ensure_ascii=False, separators=(',', ':'))}
            for index, phase in enumerate(phases)]


def decode(selector, value):
    _require(is_goal(selector) and type(value) is str)
    try:
        token = json.loads(value)
    except (ValueError, TypeError):
        raise ComputerError('office_information_contract_invalid') from None
    _require(type(token) is dict and set(token) == {'candidate', 'phase', 'desired'}
             and type(token['desired']) is bool)
    proof = verify_candidate(token['candidate'])
    capability = token['candidate']['source']['capability_id']
    _require(token['phase'] in REGISTRY[capability]['phases']
             and selector == {'type': TYPE, 'name': REGISTRY[capability]['label'], 'automation_id': ID}
             and (capability != 'word.statistics' or token['desired'] is True))
    return token, proof


def validate_sequence(values):
    relevant = [c for c in values if is_goal(c['selector'])]
    if not relevant:
        return
    _require(len(relevant) == len(values))
    token, _ = decode(relevant[0]['selector'], relevant[0]['value'])
    expected = conditions(token['candidate'], token['desired'])
    _require(len(expected) == len(relevant))
    for actual, wanted in zip(relevant, expected):
        _require({k: v for k, v in actual.items() if k != 'id'} ==
                 {k: v for k, v in wanted.items() if k != 'id'})


def semantic(condition):
    token, proof = decode(condition['selector'], condition['value'])
    return ('office_information', token['candidate']['source']['capability_id'],
            digest(proof['document']), token['phase'], token['desired'])


def observation(condition, raw, *, complete=False):
    token, _ = decode(condition['selector'], condition['value'])
    _require(raw.get('window') == condition['window'] and raw.get('verified') is True)
    return {'window': deepcopy(condition['window']), 'application': 'wps',
            'scope': 'office_information', 'controls': [{'id': 'office-information',
                **condition['selector'], 'enabled': True, 'visible': True,
                'value': condition['value'] if complete else ''}],
            'truncated': False, 'dialogs': [],
            'information': {'token_sha256': digest(token), 'verified': True,
                            'phase': token['phase'], 'raw': deepcopy(raw)}}


def verify_completion(condition, result, operation):
    token, proof = decode(condition['selector'], condition['value'])
    _require(result.get('ok') is True and result.get('state') == 'verified'
             and result.get('effects') == 'verified')
    operation = safe_root(operation)
    request = read_record(operation / 'native-request.json')
    outcome = read_record(operation / 'native-outcome.json')
    prior = _prior(operation.parents[3], condition)
    _require(request == _request(condition, proof, token, prior,
                                dispatch=_dispatch_ref(operation))
             and read_record(operation / 'native-intent.json').get('request_sha') == digest(request)
             and outcome.get('ok') is True)
    raw = outcome['result']
    _verify_raw(token, proof, raw)
    if token['phase'] == 'readback' and token['candidate']['source']['adapter']['version'] >= 2:
        _require(raw.get('view_effect') == prior['result'].get('view_effect'))
    expected = observation(condition, raw, complete=True)
    _require(result.get('observation') == expected
             and read_record(operation / 'information-after.json') == {'schema': 1, 'observation': expected})
    return expected


def _verify_raw(token, proof, raw):
    capability = token['candidate']['source']['capability_id']
    _require(type(raw) is dict and raw.get('verified') is True
             and raw.get('window') == proof['window'] and raw.get('document') == proof['document']
             and raw.get('capability_id') == capability and raw.get('phase') == token['phase']
             and raw.get('adapter') == token['candidate']['source']['adapter']
             and type(raw.get('source')) is str and bool(raw['source'])
             and type(raw.get('resource')) is dict and bool(raw['resource']))
    if token['phase'] in {'set', 'readback'}:
        _require(type(raw.get('value')) is bool and raw['value'] == token['desired']
                 and raw['resource'] == proof.get('view_binding'))
        if token['candidate']['source']['adapter']['version'] >= 2:
            effect = raw.get('view_effect')
            _require(type(effect) is dict and set(effect) == {
                'property', 'before', 'after', 'semantic_snapshot_sha', 'input_epoch',
                'document_unchanged', 'semantics_unchanged'})
            before, after = effect.get('before'), effect.get('after')
            _require(effect['property'] == 'DisplayFormulas'
                     and type(before) is dict and set(before) == {'value', 'saved'}
                     and type(after) is dict and set(after) == {'value', 'saved'}
                     and type(before['value']) is bool and before['value'] == proof.get('values', {}).get('display_formulas')
                     and before['saved'] is True and type(after['saved']) is bool
                     and type(after['value']) is bool and after['value'] == token['desired']
                     and type(raw.get('actual_saved')) is bool and raw['actual_saved'] == after['saved']
                     and effect['semantic_snapshot_sha'] == proof.get('semantic_snapshot_sha')
                     and type(effect['input_epoch']) is int and effect['input_epoch'] >= 0
                     and effect['document_unchanged'] is True and effect['semantics_unchanged'] is True)
    if token['phase'] == 'capture':
        _require(type(raw.get('value')) is dict and type(raw['value'].get('statistics')) is dict
                 and type(raw['value']['statistics'].get('words')) is int
                 and raw['value']['statistics']['words'] >= 0)
        scope = raw['value'].get('statistics_scope', {})
        checkbox = scope.get('checkbox', {})
        _require(scope.get('selection_scope') == 'whole_document'
                 and type(scope.get('include_textboxes_footnotes_endnotes')) is bool
                 and type(checkbox.get('checked')) in (int, bool) and checkbox['checked'] in (0, 1)
                 and scope['include_textboxes_footnotes_endnotes'] is bool(checkbox['checked'])
                 and type(scope.get('source')) is str and bool(scope['source']))
    if capability == 'word.statistics':
        _require(raw.get('scope') == proof.get('scope'))


def _request(condition, proof, token, resource, *, dispatch=None):
    result = {'operation': 'information', 'window': condition['window'],
            'capability_id': token['candidate']['source']['capability_id'],
            'phase': token['phase'], 'binding': proof, 'desired': token['desired'], 'resource': resource,
            'adapter': token['candidate']['source']['adapter']}
    if dispatch is not None:
        result['dispatch'] = dispatch
    return result


def _dispatch_ref(operation):
    """Locate this operation's durable intent without acquiring its held lease."""
    from . import windows_task as task
    operation = safe_root(operation)
    _require(operation.parent.name == 'operations' and operation.name.isdigit())
    events = sorted((operation.parents[1] / 'events').glob('*.json'))
    payloads = [task._load(path)[0] for path in events]
    intents = [event for event in payloads if event.get('kind') == 'intent']
    number = int(operation.name)
    _require(1 <= number <= len(intents))
    return {'operation_root': str(operation), 'task_root': str(operation.parents[3]),
            'intent_sha256': digest(intents[number - 1])}


def verify_information_dispatch(request, operation):
    """Recompute an action from the approved task before any native effect.

    The parent already holds task/stage leases. Workers inspect immutable journals
    directly, including the final pending intent, and never re-enter those locks.
    """
    from . import windows_task as task
    operation = safe_root(operation)
    dispatch = _dispatch_ref(operation)
    root = safe_root(dispatch['task_root'])
    _require(request.get('dispatch') == dispatch and not (operation / 'native-intent.json').exists())
    scan = task._scan(root)
    task._verify_sources(scan)
    _require(not scan['unsealed_effects'] and len(scan['completed']) < len(scan['goal']['conditions']))
    _verify_approved_stage(scan, root)
    condition = scan['goal']['conditions'][len(scan['completed'])]
    _require(is_goal(condition['selector']))
    token, proof = decode(condition['selector'], condition['value'])
    verify_candidate(token['candidate'], current=True)
    expected = _request(condition, proof, token, _prior(root, condition), dispatch=dispatch)
    _require(request == expected)
    latest_attempt = root / 'attempts' / f'{scan["attempts"]:04}'
    _require(operation.parents[1] == latest_attempt and not (latest_attempt / 'outcome.json').exists())
    events = sorted((latest_attempt / 'events').glob('*.json'))
    last, _ = task._load(events[-1])
    _require(last.get('kind') == 'intent' and last.get('condition_id') == condition['id']
             and last.get('candidate') == {'control_id': 'office-information', 'action': 'office_information',
                                           'value': condition['value']}
             and digest(last) == dispatch['intent_sha256'] and 'purpose' not in last)
    return {'task_sha256': scan['task_sha256'], 'intent_sha256': dispatch['intent_sha256'],
            'adapter': deepcopy(request['adapter'])}


def _verify_approved_stage(scan, root):
    from . import windows_task as task, windows_stages as stages
    binding = scan['task'].get('stage_binding')
    _require(type(binding) is dict and set(binding) == {'root', 'number'})
    stage_root = safe_root(binding['root'])
    config, _ = task._load(stage_root / 'session.json')

    class ReadOnlyStack:
        def enter_context(self, context):
            # The calling production executor owns these exact leases already.
            return None

    records = stages._records(stage_root, config, ReadOnlyStack(), locked_current=root)
    _require(records and records[-1]['root'] == root and records[-1]['approved']
             and len(records) == binding['number'])


def verify_information_resource(request):
    """Resolve an earlier resource only through its sealed approved task prefix."""
    from . import windows_task as task
    receipt = request.get('resource')
    _require(type(receipt) is dict and set(receipt) == {'root', 'sha256', 'result'})
    operation = safe_root(receipt['root'])
    _require(operation.parent.name == 'operations' and operation.name.isdigit())
    root = operation.parents[3]
    scan = task._scan(root)
    task._verify_sources(scan)
    _verify_approved_stage(scan, root)
    after = read_record(operation / 'information-after.json')
    raw = receipt['result']
    _require(digest(after) == receipt['sha256']
             and after.get('observation', {}).get('information', {}).get('raw') == raw)
    matches = []
    for condition in scan['goal']['conditions']:
        if condition['id'] not in scan['completed'] or not is_goal(condition['selector']):
            continue
        token, proof = decode(condition['selector'], condition['value'])
        if after['observation']['information']['token_sha256'] != digest(token):
            continue
        verify_candidate(token['candidate'], current=True)
        _require(proof == request.get('binding') and token['desired'] is request.get('desired')
                 and token['candidate']['source']['adapter'] == request.get('adapter')
                 and token['candidate']['source']['capability_id'] == request.get('capability_id')
                 and proof['window'] == request.get('window') and raw.get('phase') == token['phase'])
        _verify_raw(token, proof, raw)
        matches.append(condition['id'])
    _require(len(matches) == 1)
    return deepcopy(raw)


def _prior(task_root, condition):
    token, proof = decode(condition['selector'], condition['value'])
    phases = REGISTRY[token['candidate']['source']['capability_id']]['phases']
    index = phases.index(token['phase'])
    if index == 0:
        return None
    found = []
    for path in sorted(Path(task_root).glob('attempts/*/operations/*/information-after.json')):
        observed = read_record(path).get('observation', {})
        info = observed.get('information', {})
        raw = info.get('raw', {})
        previous_token = {**token, 'phase': phases[index - 1]}
        if (info.get('verified') is True and info.get('token_sha256') == digest(previous_token)
                and raw.get('phase') == phases[index - 1]
                and raw.get('document') == proof['document'] and raw.get('window') == proof['window']
                and raw.get('capability_id') == token['candidate']['source']['capability_id']):
            found.append({'root': str(path.parent), 'sha256': digest(read_record(path)), 'result': raw})
    _require(len(found) == 1)
    return found[0]


def information_options(backend, window, *, stop):
    from .office_information_host import probe_supervised
    root = safe_root(backend.parent / ('information-discover-' + uuid.uuid4().hex))
    root.mkdir(parents=True)
    try:
        proof = probe_supervised(window, root, stop=stop)
    except ComputerError as exc:
        if stop() or str(exc) not in OPTIONAL_DISCOVERY_REJECTIONS:
            raise
        write_new(root / 'optional-discovery.json', {'schema': 1, 'window': window,
                  'candidate_enabled': False, 'code': str(exc), 'effects': 'none'})
        return []
    return candidates_for(proof, root)


def observe_condition(backend, condition, *, stop):
    from .office_information_host import information_supervised
    token, proof = decode(condition['selector'], condition['value'])
    verify_candidate(token['candidate'], current=True)
    resource = _prior(backend.information_task_root, condition)
    request = _request(condition, proof, token, resource)
    request.update(phase='inspect', desired_phase=token['phase'])
    root = safe_root(backend.parent / ('information-observe-' + uuid.uuid4().hex))
    root.mkdir(parents=True)
    raw = information_supervised(request, root, stop=stop)
    _require(raw.get('document') == proof['document']
             and raw.get('capability_id') == token['candidate']['source']['capability_id']
             and raw.get('phase') == 'inspect' and type(raw.get('satisfied')) is bool)
    # Only the final phase may be independently rechecked after a sealed receipt.
    phases = REGISTRY[token['candidate']['source']['capability_id']]['phases']
    sealed = any(read_record(path).get('observation', {}).get('information', {}).get('token_sha256') == digest(token)
                 for path in Path(backend.information_task_root).glob('attempts/*/operations/*/information-after.json'))
    return observation(condition, raw, complete=sealed and token['phase'] == phases[-1] and raw.get('satisfied') is True)


def candidates(observed, condition):
    token, _ = decode(condition['selector'], condition['value'])
    _require(observed.get('scope') == 'office_information'
             and observed.get('information', {}).get('verified') is True
             and observed['information'].get('token_sha256') == digest(token)
             and observed['information'].get('phase') == token['phase'])
    return [{'control_id': 'office-information', 'action': 'office_information', 'value': condition['value']}]


def act(backend, window, control, action, value, before_sha, operation, *, stop):
    from .office_information_host import information_supervised
    observed, condition = backend.information_pending.pop(window['hwnd'])
    _require(digest(observed) == before_sha and candidates(observed, condition) == [
        {'control_id': control['id'], 'action': action, 'value': value}])
    token, proof = decode(condition['selector'], value)
    request = _request(condition, proof, token, _prior(backend.information_task_root, condition),
                       dispatch=_dispatch_ref(operation))
    try:
        raw = information_supervised(request, operation, stop=stop)
        _verify_raw(token, proof, raw)
        result = {'ok': True, 'state': 'verified', 'effects': 'verified',
                  'observation': observation(condition, raw, complete=True)}
        write_new(Path(operation) / 'information-after.json', {'schema': 1, 'observation': result['observation']})
        verify_completion(condition, result, operation)
        return result
    except Exception as exc:
        unknown = (Path(operation) / 'native-intent.json').exists()
        return {'ok': False, 'state': 'unknown' if unknown else 'failed',
                'effects': 'unknown' if unknown else 'none',
                'code': str(exc) if isinstance(exc, ComputerError) else 'office_information_failed'}


def results(scan, root):
    """Deliver values only from validated, sealed task phases."""
    values = []
    for condition in scan['goal']['conditions']:
        if not is_goal(condition['selector']) or condition['id'] not in scan['completed']:
            continue
        token, _ = decode(condition['selector'], condition['value'])
        if token['phase'] not in {'capture', 'readback'}:
            continue
        for path in sorted(Path(root).glob('attempts/*/operations/*/information-after.json')):
            obs = read_record(path)['observation']
            if obs['information']['token_sha256'] == digest(token):
                raw = obs['information']['raw']
                values.append({'capability_id': raw['capability_id'], 'value': raw['value'],
                               'source': raw['source'], 'document': raw['document'],
                               'resource': raw['resource'], 'receipt': str(path),
                               'actual_saved': raw.get('actual_saved'), 'view_effect': raw.get('view_effect')})
    return values
