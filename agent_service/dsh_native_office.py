"""Native DSH Office tools using the existing qualified, reviewed executor.

The filesystem review bridge is parent-only evidence outside the model workspace.
It transports exact plans, never model-generated approval text or executable code.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import time
import uuid

from .computer import digest, safe_root, write_new
from .computer_agent import text
from . import dsh_office as office, windows_task


TOOLS = office.REVIEW_TOOL_SPECS
REVIEW_SECONDS = 120


def _fail(code):
    raise ValueError('native_task_office_' + code)


def prepare_office(task, records, scope, artifact_refs=None, max_batches=4):
    text(task, 1000)
    records, scope = office._validate(records, scope, review_mode=True)
    refs = deepcopy(artifact_refs) if artifact_refs is not None else [None] * len(records)
    value = {'schema': 1, 'task': task, 'records': records, 'scope': scope,
             'artifact_refs': refs, 'max_batches': max_batches}
    value['sha256'] = digest(value)
    return validate_office(value, task, live=True)


def validate_office(value, task, *, live=False):
    required = {'schema', 'task', 'records', 'scope', 'artifact_refs', 'max_batches', 'sha256'}
    if (type(value) is not dict or set(value) != required or type(value['schema']) is not int
            or value['schema'] != 1 or value['task'] != task
            or value['sha256'] != digest({k: v for k, v in value.items() if k != 'sha256'})
            or type(value['artifact_refs']) is not list
            or len(value['artifact_refs']) != len(value['records'])
            or type(value['max_batches']) is not int or not 1 <= value['max_batches'] <= 4):
        _fail('scope_binding_changed')
    text(task, 1000)
    office._validate(value['records'], value['scope'], review_mode=True)
    from .artifact_source import require_external_source_file
    from .computer_goal_adapters import TASK_BASE
    for record, ref in zip(value['records'], value['artifact_refs']):
        if ref is None:
            require_external_source_file(record['path'], TASK_BASE)
    if live:
        for record in value['records']:
            path = safe_root(record['path'])
            if office._hash(path) != record['sha256']:
                _fail('source_changed')
        pairs = [(r['path'], ref) for r, ref in zip(value['records'], value['artifact_refs']) if ref is not None]
        if pairs:
            office.handoff.verify_references([p for p, _ in pairs], [r for _, r in pairs])
        candidate = office.adapter.current_candidate()
        status = office.adapter.status(office.adapter.DEFAULT_STORE, candidate)
        if status.get('mode') != 'stable' or status.get('can_execute') is not True:
            _fail('qualification_required')
    return deepcopy(value)


def frozen_scope(approval, prompt):
    validate_office(approval, approval['task'])
    return {'schema': 1, 'prompt_sha256': digest(prompt), 'approval': deepcopy(approval)}


def launch_arguments(approval, path):
    validate_office(approval, approval['task'])
    return ['--office-scope', str(path)]


def check_launch_owner(scope_file, frozen, prompt, run_root):
    """Raw CLI cannot turn a self-declared scope into a managed Office task."""
    from .dsh_native_gateway import encoded
    path, root = safe_root(scope_file), safe_root(run_root)
    folder = path.parent
    if path.name != 'office-scope.json' or re.fullmatch('[a-f0-9]{32}', folder.name) is None:
        _fail('managed_launch_required')
    saved = json.loads((folder / 'submission.json').read_text('utf-8'))
    claim = json.loads((folder / 'execution-claim.json').read_text('utf-8'))
    task_file = folder / 'task.txt'
    if (json.loads(path.read_text('utf-8')) != frozen
            or frozen != frozen_scope(frozen['approval'], prompt)
            or saved.get('id') != folder.name or saved.get('status') != 'prepared'
            or saved.get('office_scope') != frozen['approval'] or saved.get('task') != frozen['approval']['task']
            or saved.get('task_file') != str(task_file) or task_file.read_text('utf-8-sig') != prompt
            or saved.get('task_file_sha256') != sha256(task_file.read_bytes()).hexdigest()
            or saved.get('run_root') != str(root) or root != folder / 'run'
            or saved.get('workspace') != str(folder / 'workspace')
            or claim != {'id': folder.name, 'automatic_replay': False,
                         'submission_sha256': sha256(encoded(saved)).hexdigest()}
            or (folder / 'terminal.json').exists()):
        _fail('managed_launch_changed')
    # The root store checks all previous resources before writing this claim.
    # Validate its exact receipt rather than treating our own pending claim as
    # a foreign UNKNOWN resource and blocking the authorized first dispatch.
    from .dsh_gui_run import CLAIMS
    resource = json.loads((CLAIMS / ('native-' + folder.name + '.json')).read_text('utf-8'))
    case = json.loads((folder / 'case.json').read_text('utf-8'))
    if resource != {'output': str(folder), 'mode': 'dsh-native-scoped'} or case != {'windows': [], 'office': saved['office_scope']}:
        _fail('managed_claim_changed')
    return saved


def _binding(root, prompt=None):
    root = safe_root(root)
    value = json.loads((root / 'office-binding.json').read_text('utf-8'))
    if (type(value) is not dict or set(value) != {'schema', 'prompt_sha256', 'approval'}
            or type(value['schema']) is not int or value['schema'] != 1
            or type(value['prompt_sha256']) is not str
            or re.fullmatch('[a-f0-9]{64}', value['prompt_sha256']) is None
            or prompt is not None and value['prompt_sha256'] != digest(prompt)):
        _fail('binding_changed')
    validate_office(value['approval'], value['approval']['task'])
    return value


def _session(root, binding, *, review=None, stop=lambda: False, historical=False):
    approval = binding['approval']
    kind = office.OfficeSession
    if historical:
        saved = windows_task._load(Path(root) / 'office/session.json')[0]
        candidate = saved.get('candidate')
        if type(candidate) is not str or re.fullmatch('[a-f0-9]{64}', candidate) is None:
            _fail('binding_changed')
        # The original constructor still validates the *entire* saved config,
        # including contract, scope and default store/base. Only the historical
        # candidate is retained. This object has no review/continuation callback
        # and its reopened guard cannot dispatch new edits.
        class BoundHistory(kind):
            def _configuration(self):
                return {**super()._configuration(), 'candidate': candidate}
        kind = BoundHistory
    result = kind(Path(root) / 'office', approval['task'], approval['records'], approval['scope'],
        artifact_refs=approval['artifact_refs'], max_batches=approval['max_batches'],
        review_mode=True, review=review, stop=stop)
    if historical:
        result.candidate = candidate
    return result


def _review_plan(root, binding, request):
    if (type(request) is not dict or set(request) != {'schema', 'token', 'binding_sha256', 'plan'}
            or type(request['schema']) is not int or request['schema'] != 1
            or type(request['token']) is not str or re.fullmatch('[a-f0-9]{32}', request['token']) is None
            or request['binding_sha256'] != digest(binding)
            or type(request['plan']) is not dict
            or request['plan'].get('instruction') != binding['approval']['task']):
        _fail('review_binding_changed')
    parent = _session(root, binding)
    office.adapter._plan(parent._session(), request['plan'])
    office.adapter._fresh(request['plan'])
    # Only the currently pending native call can ask the parent for consent.
    requests = parent._requests()
    if not requests or requests[-1][1]['name'] != 'office_edit' or requests[-1][2] is not None:
        _fail('review_not_pending')
    state, _, blocked = parent._scan(requests[:-1])
    paths = sorted((parent.root / 'packets').glob('*.json'))
    if not paths or blocked:
        _fail('review_not_pending')
    packet, targets = parent._packet(paths[-1], state)
    if parent._goal(requests[-1][1]['arguments'], packet, targets) != request['plan']['goal']:
        _fail('review_plan_changed')
    return parent


def _wait_review(root, binding, plan, stop):
    folder = Path(root) / 'office-reviews'
    token = uuid.uuid4().hex
    request = {'schema': 1, 'token': token, 'binding_sha256': digest(binding), 'plan': plan}
    # OfficeSession owns its lease while calling this callback. The bridge only
    # reads the already prepared native plan; it never re-enters that lease.
    _review_plan(root, binding, request)
    write_new(folder / (token + '.request.json'), request)
    until = time.monotonic() + REVIEW_SECONDS
    answer = folder / (token + '.response.json')
    while not stop() and time.monotonic() < until:
        if answer.exists():
            response = json.loads(answer.read_text('utf-8'))
            if (type(response) is not dict or set(response) != {'token', 'request_sha256', 'approval'}
                    or response['token'] != token or response['request_sha256'] != digest(request)
                    or response['approval'] not in (None, plan['sha256'])):
                _fail('review_response_changed')
            write_new(folder / (token + '.closed.json'), {'request_sha256': digest(request), 'state': 'answered'})
            return response['approval']
        time.sleep(0.05)
    write_new(folder / (token + '.closed.json'), {'request_sha256': digest(request), 'state': 'cancelled'})
    return None


def new_session(root, frozen, prompt, *, stop=lambda: False):
    root = safe_root(root)
    if frozen != frozen_scope(frozen['approval'], prompt):
        _fail('binding_changed')
    validate_office(frozen['approval'], frozen['approval']['task'], live=True)
    write_new(root / 'office-binding.json', frozen)
    (root / 'office-reviews').mkdir()
    return _session(root, frozen, review=lambda plan: _wait_review(root, frozen, plan, stop), stop=stop)


def poll_reviews(root, review, stop=lambda: False):
    """Process at most one live request, returning its exact approval or rejection."""
    root = safe_root(root)
    folder = root / 'office-reviews'
    if not folder.exists():
        return 0
    binding = _binding(root)
    pending = [p for p in sorted(folder.glob('*.request.json'))
               if not p.with_name(p.name.replace('.request.', '.response.')).exists()
               and not p.with_name(p.name.replace('.request.', '.closed.')).exists()]
    if len(pending) > 1:
        _fail('review_multiple_pending')
    if not pending:
        return 0
    path = pending[0]
    request = json.loads(path.read_text('utf-8'))
    if path.name != request.get('token', '') + '.request.json':
        _fail('review_binding_changed')
    _review_plan(root, binding, request)
    approval = None if stop() or review is None else review(deepcopy(request['plan']))
    if approval is not None and (type(approval) is not str or approval != request['plan']['sha256']):
        _fail('review_approval_changed')
    if path.with_name(path.name.replace('.request.', '.closed.')).exists():
        return 0
    # Recheck exact pending plan after the UI returns, before publishing consent.
    _review_plan(root, binding, request)
    write_new(path.with_name(path.name.replace('.request.', '.response.')),
        {'token': request['token'], 'request_sha256': digest(request), 'approval': None if stop() else approval})
    return 1


def inspect_office(root, config, prompt=None, *, expected_scope=None):
    root = safe_root(root)
    enabled = bool(config.get('officeTools'))
    if not enabled:
        if expected_scope is not None or (root / 'office').exists() or (root / 'office-binding.json').exists():
            _fail('launch_scope_changed')
        return None
    if config['officeTools'] != TOOLS or config.get('readOnlyContinuation') is not False:
        _fail('launch_scope_changed')
    if prompt is None:
        prompt = json.loads((root / 'launch.json').read_text('utf-8-sig'))['task']
    binding = _binding(root, prompt)
    from . import dsh_native_scope as capability
    capability.inspect_permissions(root, capability.prepare_scope(binding['approval']['task']),
                                   prompt, Path(config['workspaceRoot']))
    if expected_scope is not None and binding != frozen_scope(expected_scope, prompt):
        _fail('binding_changed')
    if not (root / 'office/session.json').is_file():
        _fail('receipts_missing')
    parent = _session(root, binding, historical=True)
    proof = parent.inspect()
    if proof['blocked_unknown']:
        _fail('unknown_no_replay')
    inspect_reviews(root, binding, parent)
    requests = parent._requests()
    for _, request, reply in requests:
        result = reply['result'] if reply is not None else {}
        if (not result or result.get('state') == 'unknown' or result.get('effects') == 'unknown'
                or request['name'] == 'office_edit' and result.get('state') not in {'verified', 'blocked'}):
            _fail('execution_not_verified')
    # An outer successful RPC is not execution proof. Require exact one-to-one
    # agreement with the session requests whose native plans/seals were checked.
    by_call = {request['call_id']: (request, reply['result']) for _, request, reply in requests}
    if len(by_call) != len(requests) or None in by_call:
        _fail('receipts_changed')
    matched = set()
    for path in (root / 'tools').glob('*.intent.json'):
        outer = json.loads(path.read_text('utf-8'))
        if outer.get('name') not in {'office_observe', 'office_edit'}:
            continue
        call = outer.get('call_id')
        expected = by_call.get(call)
        if expected is None or call in matched:
            _fail('receipts_changed')
        request, result = expected
        actual = json.loads(path.with_name(path.name.replace('.intent.', '.result.')).read_text('utf-8'))
        final = json.loads(path.with_name(path.name.replace('.intent.', '.final.')).read_text('utf-8'))
        value = actual.get('result', {})
        if (request['name'] != outer['name'] or request['arguments'] != outer.get('arguments')
                or request['request_id'] != call or actual.get('unknown') is not False
                or final.get('unknown') is not False or value != final.get('result')
                or value.get('isError') is not False or value.get('value') != result):
            _fail('receipts_changed')
        matched.add(call)
    if matched != set(by_call):
        _fail('receipts_unpaired')
    return {**proof, 'requests': [{'request': row, 'result': reply['result']} for _, row, reply in requests]}


def inspect_reviews(root, binding, parent, *, paths=None):
    """Pair exact bridge consent with native reviews, optionally at a sealed prefix."""
    reviews = [windows_task._load(path)[0] for path in sorted(parent._evidence_paths('review-*.json'))]
    matched_reviews = set()
    root = Path(root)
    bridge = root / 'office-reviews'
    def entries(pattern):
        return [p for p in bridge.glob(pattern)
                if paths is None or p.relative_to(root).as_posix() in paths]
    bridge_stems = {p.name.removesuffix('.request.json') for p in entries('*.request.json')}
    if any(p.name.removesuffix('.closed.json') not in bridge_stems for p in entries('*.closed.json')) or any(
            p.name.removesuffix('.response.json') not in bridge_stems for p in entries('*.response.json')):
        _fail('review_receipts_changed')
    for path in sorted(entries('*.request.json')):
        request = json.loads(path.read_text('utf-8'))
        if (type(request) is not dict or set(request) != {'schema', 'token', 'binding_sha256', 'plan'}
                or type(request['schema']) is not int or request['schema'] != 1
                or type(request['token']) is not str or re.fullmatch('[a-f0-9]{32}', request['token']) is None
                or path.name != request['token'] + '.request.json'
                or request['binding_sha256'] != digest(binding)):
            _fail('review_receipts_changed')
        found = [i for i, review in enumerate(reviews) if review['plan'] == request['plan']]
        if len(found) != 1 or found[0] in matched_reviews:
            _fail('review_receipts_changed')
        matched_reviews.add(found[0])
        review = reviews[found[0]]
        closed = json.loads(path.with_name(path.name.replace('.request.', '.closed.')).read_text('utf-8'))
        if (set(closed) != {'request_sha256', 'state'} or closed['request_sha256'] != digest(request)
                or closed['state'] not in {'answered', 'cancelled'}):
            _fail('review_receipts_changed')
        response_path = path.with_name(path.name.replace('.request.', '.response.'))
        if closed['state'] == 'answered':
            response = json.loads(response_path.read_text('utf-8'))
            if response != {'token': request['token'], 'request_sha256': digest(request), 'approval': review['approval']}:
                _fail('review_receipts_changed')
        elif review['decision'] != 'rejected' or response_path.exists():
            _fail('review_receipts_changed')
    if matched_reviews != set(range(len(reviews))):
        _fail('review_receipts_unpaired')
