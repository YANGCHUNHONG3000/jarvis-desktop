"""Opt-in DSH decisions over the existing ordinary Windows task executor.

No stage scheduler or second model interface. Discovery packets are immutable;
the unchanged task executor still performs fresh native reads and verification.
"""
from copy import deepcopy
from contextlib import contextmanager, ExitStack, nullcontext
from contextvars import ContextVar
import json
from pathlib import Path

from .computer import ComputerError, digest, same_identity
from . import dsh_desktop as desktop, windows_intent as intent, windows_task as task
from . import windows_visual_proposal as visual
from .windows_stages import _semantic


CONTRACT = 'direct-windows-task-v1'
PACKET_FORMAT = 'shared-observations-v1'
PACKET_LIMIT = 300_000
_ACTIVE_DISPATCH = ContextVar('dsh_direct_dispatch', default=None)
DIRECT_STATES = frozenset({'selected', 'expanded', 'collapsed', 'focused', 'value', 'checked'})
UNSUPPORTED = ('information', 'next_hit', 'close_find', 'future_find',
               'visual_navigation', 'reviewed_control')
DIRECT_VALUE_CONTRACT = (
    'selected/expanded/focused require true; collapsed requires false; checked uses the desired boolean. '
    'focused requires retain=false. value uses a plain single-line Find string of at most 300 characters '
    'taken literally from the original instruction, or empty; only an already observed Find field is supported. '
    'Use only the listed ID and states. Keep unfinished work in remaining_instruction.')
DIRECT_TOOL_SPECS = deepcopy(desktop.TOOL_SPECS)
DIRECT_TOOL_SPECS[0]['description'] = (
    'Observe authorized windows and list ordinary supported candidate IDs. No action or model call. '
    'The packet explicitly lists unsupported capabilities; these are not completed or delegated.')
DIRECT_TOOL_SPECS[1]['description'] = (
    'Choose one ordinary condition from the latest packet. The original Windows task executor '
    'independently observes, executes and verifies it under the fixed parent scope. '
    'Never repeat completed work; unknown stops permanently. No information, next_hit, close_find, '
    'future Find opening, visual navigation or reviewed controls; no implicit fallback. ' + DIRECT_VALUE_CONTRACT)
DIRECT_TOOL_SPECS[1]['parameters']['properties']['conditions']['items']['properties']['state']['enum'] = sorted(DIRECT_STATES)


class _OrdinaryPolicy:
    """Keep original policy checks while avoiding discovery of excluded resources."""
    allow_information_options = False
    allow_office_options = False
    allow_visual_options = False

    def __init__(self, backend):
        self.backend = backend

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def allowed(self, observation, control, action, value):
        return (action in {*intent._ACTIONS.values(), 'reveal'}
                and self.backend.allowed(observation, control, action, value))

    def candidates(self, observation, condition):
        candidates = self.backend.candidates(observation, condition)
        if any(c.get('action') not in {*intent._ACTIONS.values(), 'reveal'} for c in candidates):
            raise ComputerError('dsh_direct_preparation_unsupported')
        return candidates

    def act(self, window, control, action, value, before, operation, *, stop):
        if action not in {*intent._ACTIONS.values(), 'reveal'}:
            raise ComputerError('dsh_direct_preparation_unsupported')
        return self.backend.act(window, control, action, value, before, operation, stop=stop)


class DirectDesktopSession(desktop.DesktopSession):
    def _configuration(self):
        return {**super()._configuration(), 'schema': 2, 'contract': CONTRACT}

    def _stage_root(self):
        return None

    def _packet_targets(self, packet):
        """Rehydrate only verified local references, never model-provided selectors."""
        if (packet.get('packet_format') != PACKET_FORMAT
                or type(packet.get('observations')) is not list
                or len(packet['observations']) != len(self.windows)
                or type(packet.get('targets')) is not dict):
            raise ComputerError('dsh_direct_packet_invalid')
        observations = []
        for record, window in zip(packet['observations'], self.windows):
            if (type(record) is not dict or set(record) != {'observation', 'sha256'}
                    or digest(record['observation']) != record['sha256']):
                raise ComputerError('dsh_direct_packet_invalid')
            observations.append(task._observation(record['observation'], window))
        targets = {}
        for target_id, reference in packet['targets'].items():
            if (type(reference) is not dict or set(reference) != {'observation', 'selector', 'states'}
                    or type(reference['observation']) is not int
                    or not 0 <= reference['observation'] < len(observations)
                    or type(reference['states']) is not list or not reference['states']
                    or any(s not in DIRECT_STATES for s in reference['states'])):
                raise ComputerError('dsh_direct_packet_invalid')
            observation = observations[reference['observation']]
            selector = task._selector(reference['selector'])
            if task.locate(observation, selector) is None:
                raise ComputerError('dsh_direct_packet_invalid')
            windows = packet['context']['windows']
            rows = [r for r in windows[reference['observation']]['candidates'] if r['id'] == target_id]
            if len(rows) != 1 or any(s not in reference['states'] for s in rows[0]['states']):
                raise ComputerError('dsh_direct_packet_invalid')
            targets[target_id] = (observation, selector, reference['states'])
        return targets

    def _save_packet(self, context, observations, targets, view):
        shared = [{'observation': desktop._json(o), 'sha256': digest(o)} for o in observations]
        refs = {}
        for target_id, (observation, selector, states) in targets.items():
            matches = [i for i, record in enumerate(shared) if record['sha256'] == digest(observation)]
            if len(matches) != 1:
                raise ComputerError('dsh_direct_packet_invalid')
            refs[target_id] = {'observation': matches[0], 'selector': selector, 'states': states}
        packet = {'schema': 2, 'contract': CONTRACT, 'packet_format': PACKET_FORMAT,
                  'context': context, 'observations': shared, 'targets': refs,
                  'completed_stages': view['completed_stages'],
                  'remaining_instruction': view['remaining_instruction'],
                  'sequence': len(list((self.root / 'packets').glob('*.json'))) + 1}
        packet['observation_id'] = digest(packet)
        envelope = {'schema': 1, 'payload': packet, 'sha256': digest(packet)}
        if len(json.dumps(envelope, ensure_ascii=False).encode('utf-8')) > PACKET_LIMIT:
            raise ComputerError('dsh_direct_packet_limit')
        self._packet_targets(packet)
        task._save(self.root / 'packets' / f'{packet["sequence"]:04}.json', packet)
        return packet

    def _records(self, *, locked_current=None, leases=None):
        records = []
        for index, path in enumerate(sorted(self._evidence_paths('direct-*.json')), 1):
            row = task._load(path)[0]
            expected = {'schema', 'number', 'session_sha256', 'request', 'request_sha256',
                        'packet', 'packet_sha256', 'task_root', 'task_sha256', 'previous_inventory', 'provider_binding'}
            if (path.name != f'direct-{index:02}.json' or set(row) != expected
                    or row['schema'] != 1 or row['number'] != index
                    or row['session_sha256'] != digest(self._configuration())
                    or row['previous_inventory'] != (records[-1]['inventory'] if records else None)):
                raise ComputerError('dsh_direct_evidence_changed')
            request_path = self.root / 'requests' / row['request']
            if request_path.parent != self.root / 'requests' or not request_path.name.endswith('.intent.json'):
                raise ComputerError('dsh_direct_evidence_changed')
            request = task._load(request_path)[0]
            if (digest(request) != row['request_sha256'] or request.get('name') != 'desktop_step'
                    or request['arguments']['observation_id'] != row['packet_sha256']):
                raise ComputerError('dsh_direct_evidence_changed')
            packet_path = self.root / 'packets' / row['packet']
            if packet_path.parent != self.root / 'packets':
                raise ComputerError('dsh_direct_evidence_changed')
            packet = task._load(packet_path)[0]
            if (packet.get('schema') != 2 or packet.get('contract') != CONTRACT
                    or packet.get('observation_id') != row['packet_sha256']
                    or digest({k: v for k, v in packet.items() if k != 'observation_id'}) != row['packet_sha256']):
                raise ComputerError('dsh_direct_evidence_changed')
            item = self._validate_condition(request['arguments']['conditions'][0], packet)
            target = self._packet_targets(packet).get(item['id'])
            if (item['state'] not in DIRECT_STATES or type(target) is not tuple or len(target) != 3
                    or item['state'] not in target[2]):
                raise ComputerError('dsh_direct_evidence_changed')
            expected_goal = task.validate_goal({'schema': 1, 'instruction': request['arguments']['stage_instruction'],
                'max_steps': 12, 'conditions': [intent._condition(target[0], target[1], item['state'],
                    item['value'], retain=item['retain'])]})
            child = Path(row['task_root'])
            if child.parent != self.root / 'tasks' or any(child == r['root'] for r in records):
                raise ComputerError('dsh_direct_evidence_changed')
            lease = nullcontext() if child == locked_current else task._own(child)
            if leases is not None:
                leases.enter_context(lease)
                lease = nullcontext()
            with lease:
                scan = task._scan(child)
                task._verify_sources(scan)
                goal = desktop.validate_scope_goal(self.scope, scan['goal'])
                if (scan['task_sha256'] != row['task_sha256']
                        or scan['task'].get('stage_binding') != {'root': str(self.root), 'number': index}
                        or scan['task'].get('provider_binding') != row['provider_binding']
                        or self.backend is not None and row['provider_binding'] != getattr(self.backend, 'provider_binding', None)
                        or len(goal['conditions']) != 1
                        or goal != expected_goal):
                    raise ComputerError('dsh_direct_evidence_changed')
                if any(_semantic(goal['conditions'][0]) == _semantic(r['scan']['goal']['conditions'][0])
                       for r in records if r['summary']['state'] == 'verified'):
                    raise ComputerError('dsh_direct_completed_target_repeated')
                if records and records[-1]['summary']['state'] != 'verified':
                    raise ComputerError('dsh_direct_unsettled_task')
                summary, inventory = task._summary(child, scan), task._inventory(child)
            seal_path = self.root / f'sealed-{index:02}.json'
            seal = {'schema': 1, 'record_sha256': digest(row), 'inventory': inventory,
                    'summary_sha256': digest(summary)}
            reply_path = request_path.with_name(request_path.name.replace('.intent.json', '.result.json'))
            reply = task._load(reply_path)[0]['result'] if reply_path.exists() else None
            interrupted = (reply is not None and reply.get('state') == 'unknown'
                           and reply.get('effects') == 'unknown' and 'execution_number' not in reply)
            if seal_path.exists():
                if task._load(seal_path)[0] != seal:
                    raise ComputerError('dsh_direct_evidence_changed')
            elif reply is not None and not interrupted:
                raise ComputerError('dsh_direct_evidence_changed')
            if reply is not None and not interrupted:
                if (reply.get('execution_number') != index
                        or reply.get('child_summary_sha256') != digest(summary)):
                    raise ComputerError('dsh_direct_evidence_changed')
            records.append({'row': row, 'root': child, 'scan': scan, 'summary': summary,
                            'inventory': inventory, 'seal': seal, 'request': request})
        return records

    def _requests(self):
        requests = super()._requests()
        records = self._records()
        registered = {r['row']['request']: r['row']['number'] for r in records}
        if any(reply is not None and 'execution_number' in reply['result']
               and registered.get(path.name) != reply['result']['execution_number']
               for path, _, reply in requests):
            raise ComputerError('dsh_direct_evidence_changed')
        if {p.name for p in self._evidence_paths('sealed-*.json')} - {
                f'sealed-{r["row"]["number"]:02}.json' for r in records}:
            raise ComputerError('dsh_direct_evidence_changed')
        return requests

    def _view(self):
        records = self._records()
        current = records[-1] if records else None
        remaining = current['request']['arguments']['remaining_instruction'] if current else self.instruction
        return {'contract': CONTRACT, 'completed_stages': [
                    {'number': r['row']['number'], 'instruction': r['scan']['goal']['instruction']}
                    for r in records if r['summary']['state'] == 'verified'],
                'remaining_instruction': remaining, 'stage_number': len(records),
                'summary': current['summary'] if current else None,
                'provider_binding': deepcopy(current['row']['provider_binding'] if current else
                                             getattr(self.backend, 'provider_binding', None)),
                'task_completion': 'requires_independent_acceptance',
                'required_information_verified': False, 'information_results': [],
                'unsupported_capabilities': list(UNSUPPORTED)}

    def _observe(self, args, meter):
        if args:
            raise ComputerError('dsh_desktop_observe_arguments_invalid')
        view = self._view()
        if view['summary'] and view['summary']['state'] != 'verified':
            raise ComputerError('dsh_direct_unsettled_task')
        policy = _OrdinaryPolicy(meter)

        def capture(instruction, fresh, client, *, stop, visual_options):
            for observed, window in zip(fresh, self.windows):
                if (not same_identity(observed.get('window', {}), window)
                        or observed.get('truncated') is not False or type(observed.get('dialogs')) is not list):
                    raise ComputerError('dsh_direct_observation_invalid')
            try:
                wire, targets = intent._context(instruction, fresh, (), policy=(
                    policy if getattr(meter, 'provider_binding', None) is not None else None))
                context = json.loads(wire)
            except ComputerError as exc:
                if str(exc) != 'windows_intent_no_supported_targets':
                    raise
                targets = {}
                context = {'instruction': instruction, 'windows': [
                    {'id': f'W{i}', 'application': o['application'], 'candidates': []}
                    for i, o in enumerate(fresh, 1)]}
            for window, observed in zip(context['windows'], fresh):
                if observed.get('application') == 'explorer' and 'explorer_content' in observed:
                    window['explorer_content'] = deepcopy(observed['explorer_content'])
                kept = []
                for row in window['candidates']:
                    row['states'] = [s for s in row['states'] if s in DIRECT_STATES and s in self.scope['states']]
                    if not row.get('future_find') and row['states'] and len(targets[row['id']]) == 3:
                        kept.append(row)
                    else:
                        targets.pop(row['id'], None)
                window['candidates'] = kept
            context.update(original_instruction=self.instruction,
                           completed_stages=[r['instruction'] for r in view['completed_stages']],
                           execution_contract=CONTRACT, unsupported_capabilities=list(UNSUPPORTED),
                           unsupported_capabilities_are_unfulfilled_if_requested=True)
            captured = desktop.CaptureReady(context, fresh)
            captured.targets = targets
            raise captured

        try:
            visual.propose(view['remaining_instruction'] or self.instruction,
                           [{'window': w} for w in self.windows], policy, None,
                           stop=self.stop, intent_mapper=capture)
        except desktop.CaptureReady as captured:
            packet = self._save_packet(captured.context, captured.fresh, captured.targets, view)
            return {'ok': True, 'state': 'observed', 'observation_id': packet['observation_id'],
                    'context': packet['context'], 'completed_stages': packet['completed_stages'],
                    'remaining_instruction': packet['remaining_instruction'], 'effects': 'none',
                    'unsupported_capabilities': list(UNSUPPORTED),
                    'ordinary_candidates_available': bool(captured.targets)}
        raise ComputerError('dsh_desktop_capture_not_completed')

    def _step(self, args, meter, dispatched):
        packet = self._step_packet(args)
        item = args['conditions'][0]
        if type(item) is dict and item.get('state') not in DIRECT_STATES:
            raise ComputerError('dsh_direct_capability_unsupported')
        self._validate_condition(item, packet)
        policy = _OrdinaryPolicy(meter)
        goal = intent._goal(args['stage_instruction'], {'conditions': [item]}, self._packet_targets(packet), policy=(
            policy if getattr(meter, 'provider_binding', None) is not None else None))
        desktop.validate_scope_goal(self.scope, goal)
        records = self._records()
        if len(records) >= 6:
            raise ComputerError('dsh_direct_execution_limit')
        if any(_semantic(goal['conditions'][0]) == _semantic(r['scan']['goal']['conditions'][0])
               for r in records if r['summary']['state'] == 'verified'):
            raise ComputerError('dsh_direct_completed_target_repeated')
        pending = [(p, r) for p, r, reply in super()._requests() if reply is None]
        if len(pending) != 1 or pending[0][1]['arguments'] != args:
            raise ComputerError('dsh_direct_parent_request_invalid')
        if self.reopened:
            self.continuation_guard(self, 'desktop_step', args, pending[0][1]['request_id'])
        child = task.create(self.root / 'tasks', goal,
                            stage_binding={'root': str(self.root), 'number': len(records)+1},
                            provider_binding=getattr(meter, 'provider_binding', None))
        row = {'schema': 1, 'number': len(records)+1, 'session_sha256': digest(self._configuration()),
               'request': pending[0][0].name, 'request_sha256': digest(pending[0][1]),
               'packet': f'{packet["sequence"]:04}.json',
               'packet_sha256': packet['observation_id'], 'task_root': str(child),
               'task_sha256': task._load(child / 'task.json')[1],
               'provider_binding': deepcopy(getattr(meter, 'provider_binding', None)),
               'previous_inventory': records[-1]['inventory'] if records else None}
        task._save(self.root / f'direct-{row["number"]:02}.json', row)
        dispatched[0] = True
        token = _ACTIVE_DISPATCH.set((self, child, digest(row)))
        try:
            task.run(child, policy, stop=self.stop)
        finally:
            _ACTIVE_DISPATCH.reset(token)
        record = self._records()[-1]
        task._save(self.root / f'sealed-{row["number"]:02}.json', record['seal'])
        summary, scan = record['summary'], record['scan']
        state = summary['state']
        no_effect = state != 'verified' and scan['actions'] == 0 and not scan['uncertain']
        return {'ok': state == 'verified',
                'state': 'blocked' if no_effect else state if state in {'verified', 'failed'} else 'unknown',
                'effects': 'none' if no_effect else 'verified' if state == 'verified' else 'unknown',
                'code': summary.get('cause_code') or summary['code'],
                'execution_number': row['number'], 'child_summary_sha256': digest(summary),
                'stage_number': row['number'], **{k: self._view()[k] for k in (
                    'completed_stages', 'remaining_instruction', 'task_completion', 'required_information_verified')},
                'automatic_goal_approvals': 1, 'resumable': False}

    def inspect(self):
        view = super().inspect()
        with self._own():
            records = self._records()
            view['contract'] = CONTRACT
            view['metrics']['actions'] = sum(r['scan']['actions'] for r in records)
        return view


@contextmanager
def dispatch_guard(child, binding):
    """Authorize only the current live parent call; persisted children cannot resume."""
    active = _ACTIVE_DISPATCH.get()
    child = Path(child)
    if active is None:
        raise ComputerError('dsh_direct_live_parent_required')
    session, expected_child, row_sha = active
    if session.reopened:
        if session.continuation_guard is None:
            raise ComputerError('dsh_direct_live_parent_required')
        row = task._load(session.root / f'direct-{binding["number"]:02}.json')[0]
        request = task._load(session.root / 'requests' / row['request'])[0]
        session.continuation_guard(session, request['name'], request['arguments'], request['request_id'])
    if (expected_child != child
            or binding.get('root') != str(session.root) or session.stop()
            or task._load(session.root / 'session.json')[0] != session._configuration()):
        raise ComputerError('dsh_direct_live_parent_required')
    with ExitStack() as leases:
        records = session._records(locked_current=child, leases=leases)
        current = records[-1] if records else None
        requests = desktop.DesktopSession._requests(session)
        pending = [(p, r) for p, r, reply in requests if reply is None]
        if (not current or current['root'] != child or current['row']['number'] != binding.get('number')
                or digest(current['row']) != row_sha or current['scan']['attempts'] != 0
                or len(pending) != 1 or digest(pending[0][1]) != current['row']['request_sha256']
                or any(r['summary']['state'] != 'verified' for r in records[:-1])
                or any(reply is not None and (reply['result'].get('state') == 'unknown'
                       or reply['result'].get('effects') == 'unknown') for _, _, reply in requests)):
            raise ComputerError('dsh_direct_parent_dispatch_invalid')
        yield
