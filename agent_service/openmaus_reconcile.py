"""Reconcile a stopped original OpenMaus task from local, immutable evidence.

No upstream process, CloudClient, MCP connection or execution API is constructed.
SQLite files (including WAL) are copied before querying so even SQLite shared
memory writes cannot touch the original home or shared spending ledger.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile

from . import budget, openmaus_dispatch as dispatch, openmaus_runtime as runtime
from . import office_workflow as workflow, task_history


class ReconcileError(ValueError):
    """A fixed reason code, never source text or a credential."""


def _require(condition, code):
    if not condition:
        raise ReconcileError('openmaus_reconcile_' + code)


def _json(raw):
    return json.loads(raw, object_pairs_hook=dispatch._unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


class _Files:
    def __init__(self):
        self.files = {}
        self.absent = set()
        self.directories = {}

    def raw(self, path, maximum=2_000_000):
        path = Path(path).absolute()
        _require(not task_history._linked(path) and path.is_file(), 'evidence_missing_or_linked')
        stat = path.stat()
        _require(0 <= stat.st_size <= maximum, 'evidence_size')
        raw = path.read_bytes()
        proof = {'sha256': sha256(raw).hexdigest(), 'size': len(raw), 'mtime_ns': stat.st_mtime_ns}
        _require(path.stat().st_mtime_ns == stat.st_mtime_ns and len(raw) == stat.st_size,
                 'evidence_changed_during_read')
        _require(path not in self.files or self.files[path] == proof, 'evidence_changed_during_read')
        self.files[path] = proof
        return raw

    def read(self, path):
        return _json(self.raw(path))

    def glob(self, directory, pattern):
        directory = Path(directory).absolute()
        _require(not task_history._linked(directory) and directory.is_dir(), 'evidence_missing_or_linked')
        paths = sorted(directory.glob(pattern))
        self.directories[(directory, pattern)] = paths
        return paths

    def missing(self, path):
        path = Path(path).absolute()
        _require(not task_history._linked(path) and not path.exists(), 'unexpected_evidence')
        self.absent.add(path)

    def check(self):
        for path in list(self.files):
            self.raw(path, maximum=128_000_000)
        for path in self.absent:
            _require(not path.exists() and not task_history._linked(path), 'evidence_changed_during_read')
        for (directory, pattern), paths in self.directories.items():
            _require(sorted(directory.glob(pattern)) == paths, 'evidence_changed_during_read')

    def database(self, path, directory):
        """Snapshot DB and WAL without opening the source with sqlite3."""
        path = Path(path).absolute()
        destination = Path(directory) / (str(len(self.files)) + '-' + path.name)
        destination.write_bytes(self.raw(path, maximum=128_000_000))
        wal = path.with_name(path.name + '-wal')
        if wal.exists():
            # A zero-byte WAL contains no pages and need not be copied.
            if wal.stat().st_size:
                destination.with_name(destination.name + '-wal').write_bytes(
                    self.raw(wal, maximum=128_000_000))
            else:
                self.raw(wal)
        else:
            self.missing(wal)
        db = sqlite3.connect(destination.as_uri() + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        return closing(db)


def _binding(job, files):
    root = Path(job['root'])
    intent = files.read(root / 'dispatch-intent.json')
    targets = files.read(root / 'targets.json')
    _require(intent.get('job_sha256') == workflow._hash(job)
             and set(targets) == {'bot_id', 'task_id', 'send_id'}
             and targets['send_id'] == job['marker']
             and all(isinstance(value, str) and value for value in targets.values()), 'dispatch_changed')
    for key, name in [('runtime_root', 'runtime'), ('gateway_root', 'gateway'), ('mcp_evidence', 'mcp')]:
        path = Path(intent[key])
        _require(path.is_absolute() and not task_history._linked(path)
                 and path.resolve() == (root / name).resolve(), 'dispatch_path_changed')
    process, stopped = files.read(root / 'process.json'), files.read(root / 'process-stopped.json')
    _require(type(process.get('pid')) is int and process['pid'] > 0
             and stopped.get('pid') == process['pid'] and type(stopped.get('returncode')) is int
             and process.get('automatic_tasks') is False
             and process.get('runtime_root') == intent['runtime_root'], 'process_not_stopped')
    runtime_proof = dispatch._runtime_rejection_proof(intent)
    manifest = files.read(Path(intent['runtime_root']) / 'runtime-manifest.json')
    _require(files.files[Path(intent['runtime_root']) / 'runtime-manifest.json']['sha256']
             == intent['runtime_manifest_sha256'], 'runtime_changed')
    # The reused pinned-runtime verifier has just hashed the complete package.
    # Do not read its 1715 files twice more for a local status refresh.
    _require(sha256(files.raw(Path(intent['runtime_root']) / 'openmaus_node_guard.cjs')).hexdigest()
                 == manifest['guard_sha256']
             and sha256(files.raw(Path(intent['runtime_root']) / 'home/.openmausbot/config.json')).hexdigest()
                 == manifest['runtime_config_sha256'], 'runtime_changed')
    start = files.read(Path(intent['gateway_root']) / 'started.json')
    gateway_stop = files.read(Path(intent['gateway_root']) / 'stopped.json')
    _require(start.get('proof_kind') == 'production'
             and start.get('automatic_tasks') is False
             and start.get('request_text_sha256') == job['prompt_sha256']
             and start.get('request_marker_sha256') == sha256(
                 ('JARVIS_DEVELOPMENT_REQUEST:' + job['marker']).encode()).hexdigest()
             and files.files[Path(intent['gateway_root']) / 'started.json']['sha256']
                 == intent['gateway_start_sha256']
             and gateway_stop.get('proof_kind') == 'production'
             and gateway_stop.get('state') == 'stopped' and gateway_stop.get('unknown') is False
             and gateway_stop.get('automatic_tasks') is False, 'gateway_not_stopped_or_changed')
    return intent, targets, gateway_stop, runtime_proof


def _rpc(job, intent, targets, observation, observations, returned, files):
    root, mcp = Path(job['root']), Path(intent['mcp_evidence'])
    bot, task, sent = [files.read(root / name) for name in ('bot.json', 'task.json', 'dispatched.json')]
    _require(bot.get('success') is True and bot.get('bot', {}).get('id') == targets['bot_id']
             and task.get('success') is True and task.get('targetType') == 'bot'
             and task.get('targetId') == targets['bot_id']
             and task.get('task', {}).get('taskId') == targets['task_id']
             and sent.get('success') is True and sent.get('botId') == targets['bot_id']
             and sent.get('taskId') == targets['task_id']
             and isinstance(sent.get('messageId'), str) and bool(sent['messageId']), 'target_changed')
    values = [None, files.read(root / 'health.json'), bot, task, sent]
    names = [None, 'get_system_health', 'create_bot', 'create_task',
             'send_bot_message']
    arguments = [None, {}, {'name': 'Jarvis adapter ' + job['marker'][-8:],
        'instance_id': runtime.INSTANCE, 'model': runtime.MODEL,
        'description': 'Return the requested JSON only. No tools, scheduling or user contact.'},
        {'target_type': 'bot', 'target_id': targets['bot_id'], 'title': 'Jarvis isolated adapter proposal'},
        {**targets, 'text': job['prompt']}]
    # The production CLI performs at most five consecutive reads of this exact
    # original conversation. Persisted observation filenames are random UUIDs;
    # RPC sequence, not filename order, determines their chronology.
    remaining = list(observations.values())
    wait_count = len(remaining)
    for _ in range(wait_count):
        values.append(None)
        names.append('wait_for_conversation')
        arguments.append(None)
    if returned is not None:
        values.append(returned['messages'])
        names.append('get_bot_messages')
        arguments.append({'bot_id': targets['bot_id'], 'task_id': targets['task_id'], 'limit': 20})
    requests = files.glob(mcp, 'rpc-*-intent.json')
    _require(len(requests) == len(values)
             and len(files.glob(mcp, 'rpc-*-response.json')) == len(values), 'rpc_incomplete_or_extra')
    for index, path in enumerate(requests):
        request = files.read(path)
        response = files.read(path.with_name(path.name.replace('-intent.json', '-response.json')))
        _require(path.name == 'rpc-%04d-intent.json' % (index + 1)
                 and request.get('id') == response.get('id') and 'error' not in response, 'rpc_changed')
        if index == 0:
            _require(request.get('method') == 'initialize' and type(response.get('result')) is dict,
                     'rpc_changed')
            continue
        params = request.get('params', {})
        args = params.get('arguments', {})
        _require(request.get('method') == 'tools/call' and params.get('name') == names[index], 'rpc_changed')
        value = dispatch._tool_reply(response)
        if 5 <= index < 5 + wait_count:
            _require(value in remaining and value.get('targetType') == 'bot'
                     and value.get('targetId') == targets['bot_id']
                     and value.get('taskId') == targets['task_id'], 'rpc_observation_changed')
            remaining.remove(value)
            if index == 4 + wait_count:
                _require(value == observation, 'rpc_final_observation_changed')
            else:
                _require(value.get('state') in {'running', 'timed-out', 'working'}
                         and value.get('status') not in {'failed', 'unknown', 'settled', 'needs-user'},
                         'rpc_earlier_turn_unknown')
                users = [message for message in value.get('messages', []) if message.get('role') == 'user']
                _require(len(users) == 1 and users[0].get('kind') == 'text'
                         and users[0].get('text') == job['prompt']
                         and users[0].get('id') == sent['messageId'], 'rpc_earlier_prompt_changed')
            _require(set(args) == {'target_type', 'target_id', 'task_id', 'scope', 'timeout_seconds'}
                     and args.get('target_type') == 'bot' and args.get('target_id') == targets['bot_id']
                     and args.get('task_id') == targets['task_id'] and args.get('scope') == 'job'
                     and type(args.get('timeout_seconds')) is int and 1 <= args['timeout_seconds'] <= 45,
                     'rpc_changed')
        else:
            _require(value == values[index] and args == arguments[index], 'rpc_changed')
    _require(not remaining, 'rpc_observation_missing')
    return sent


def _persistent(job, intent, targets, observation, sent, candidate, files, directory):
    home = Path(intent['runtime_root']) / 'home/.openmausbot'
    bots = files.read(home / 'bots.json')
    matches = [bot for bot in bots if bot.get('id') == targets['bot_id']]
    _require(len(matches) == 1, 'persistent_bot_changed')
    bot = matches[0]
    tasks = [task for task in bot.get('tasks', []) if task.get('threadId') == targets['task_id']]
    _require(bot.get('threadId') == targets['task_id'] and len(tasks) == 1
             and bot.get('modelSelection') == {'instanceId': runtime.INSTANCE, 'model': runtime.MODEL}
             and tasks[0].get('usage') == next(task['usage'] for task in observation['target']['tasks']
                                             if task['taskId'] == targets['task_id']), 'persistent_task_changed')
    with files.database(home / 'messages.db', directory) as db:
        rows = db.execute('SELECT * FROM messages WHERE thread_id=? ORDER BY at,id',
                          (targets['task_id'],)).fetchall()
        leaves = db.execute('SELECT active_leaf_id FROM thread_state WHERE thread_id=?',
                            (targets['task_id'],)).fetchall()
    _require(len(rows) == 3 and len(leaves) == 1, 'persistent_messages_incomplete')
    messages = []
    for row in rows:
        message = _json(row['json'])
        _require(all(message.get(key) == row[key] for key in ('id', 'at', 'role', 'kind'))
                 and message.get('text') == row['text'], 'persistent_message_columns_changed')
        messages.append(message)
    projected = [{key: message[key] for key in ('at', 'id', 'kind', 'role', 'text', 'tool')
                  if key in message} for message in messages]
    _require(projected == observation['messages'] and leaves[0]['active_leaf_id'] == messages[-1]['id']
             and messages[0].get('parentId') is None and messages[0].get('role') == 'user'
             and messages[0].get('kind') == 'text' and messages[0].get('text') == job['prompt']
             and messages[0].get('id') == sent['messageId']
             and messages[0].get('at') == sent.get('at')
             and messages[0].get('sendId') == targets['send_id']
             # Pinned upstream leaves this flag true after its explicit input
             # rejection. The stopped zero-call proof, not clearing the flag,
             # permits classifying that historical failure.
             and messages[0].get('requestPending') is (candidate is None)
             and messages[1].get('parentId') == messages[0]['id']
             and messages[2].get('parentId') == messages[1]['id'], 'persistent_transcript_changed')
    succeeded = candidate is not None
    _require(messages[2].get('kind') == 'digest' and messages[2].get('turnSucceeded') is succeeded,
             'persistent_turn_unknown')
    if succeeded:
        _require(messages[1].get('role') == 'bot' and messages[1].get('kind') == 'text'
                 and messages[1].get('turnTerminal') is True and messages[1].get('turnSucceeded') is True
                 and messages[1].get('requestMessageId') == messages[0]['id']
                 and _json(messages[1]['text']) == candidate, 'persistent_result_changed')
    with files.database(home / 'runtime.db', directory) as db:
        assignments = db.execute('SELECT * FROM assignments WHERE assignee_thread_id=? OR requester_thread_id=?',
                                 (targets['task_id'], targets['task_id'])).fetchall()
    _require(len(assignments) == 1, 'persistent_assignment_ambiguous')
    row = assignments[0]
    assignment = _json(row['json'])
    status = 'completed' if succeeded else 'failed'
    _require(row['assignee_bot_id'] == targets['bot_id'] and row['assignee_thread_id'] == targets['task_id']
             and row['requester_thread_id'] == targets['task_id'] and row['parent_id'] is None
             and row['root_id'] == row['id'] == assignment.get('id') == assignment.get('rootId')
             and row['status'] == assignment.get('status') == status
             and row['finished_at'] == assignment.get('finishedAt') and type(row['finished_at']) is int
             and assignment.get('brief') == job['prompt']
             and assignment.get('executions') == 1 and assignment.get('restarts') == 0
             and assignment.get('assignee') == {'botId': targets['bot_id'],
                 'destination': {'kind': 'standing_thread', 'threadId': targets['task_id']}},
             'persistent_assignment_changed')
    if succeeded:
        _require(assignment.get('outcome') == 'done'
                 and assignment.get('evidence') == {'toolCalls': 0, 'okToolCalls': 0, 'errors': []}
                 and assignment.get('result') == messages[1]['text']
                 and observation['job'].get('roots') == [row['id']]
                 and len(observation['job'].get('nodes', [])) == 1
                 and observation['job']['nodes'][0].get('id') == row['id'], 'persistent_assignment_result_changed')
    else:
        error = 'error: upstream HTTP 400: {"error":{"code":"gateway_request_not_armed"}}'
        _require(assignment.get('outcome') == 'provider_error'
                 and assignment.get('evidence') == {'toolCalls': 0, 'okToolCalls': 0, 'errors': [error]}
                 and assignment.get('result') == 'Upstream HTTP 400: {"error":{"code":'
                     '"gateway_request_not_armed"}}. No tool calls were seen before it stopped.',
                 'persistent_rejection_changed')
    return {'bot_id': targets['bot_id'], 'task_id': targets['task_id'], 'send_id': targets['send_id'],
            'assignment_id': row['id'], 'assignment_status': status, 'messages': len(messages)}


def _paid(job, intent, candidate, bot_text, stopped, files, directory):
    gateway = Path(intent['gateway_root'])
    calls = files.glob(gateway, 'call-*')
    _require(1 <= len(calls) <= 2 and type(stopped.get('calls_claimed')) is int
             and stopped['calls_claimed'] == len(calls), 'gateway_calls_unknown')
    proven = []
    with files.database(budget.DEFAULT_LEDGER, directory) as db:
        for call in calls:
            files.missing(call / 'unknown.json')
            request, result, response = [files.read(call / name) for name in
                                          ('intent.json', 'result.json', 'response.json')]
            body = request['request']
            messages = body['messages']
            _require(request.get('proof_kind') == result.get('proof_kind') == 'production'
                     and result.get('state') == 'completed'
                     and result.get('response_sha256') == files.files[call / 'response.json']['sha256']
                     and result.get('request_sha256') == request.get('request_sha256')
                         == sha256(dispatch._bytes(body)).hexdigest()
                     and messages[-1] == {'role': 'user', 'content': job['prompt']}
                     and sum(m.get('role') == 'user' for m in messages) == 1
                     and all(m.get('role') in {'system', 'user'} for m in messages), 'paid_response_changed')
            proof = result.get('last_call', {})
            row = db.execute('SELECT * FROM reservations WHERE id=?', (proof.get('reservation_id'),)).fetchone()
            usage = {key: proof.get('usage', {}).get(key) for key in
                     ('prompt_tokens', 'completion_tokens', 'total_tokens')}
            _require(row is not None and dict(row) == result.get('ledger_row')
                     and row['settled_at'] is not None and proof.get('state') == 'settled'
                     and row['charge_micro'] == proof.get('charged_micro')
                     and _json(row['usage_json']) == usage and proof.get('provider') == 'openai'
                     and bool(proof.get('model')) and proof.get('model') == proof.get('returned_model'),
                     'ledger_unproven')
            content = response['choices'][0]['message']['content']
            value = _json(content)
            _require(result.get('cloud_result_sha256') == sha256(dispatch._bytes(value)).hexdigest(),
                     'paid_response_changed')
            if value == candidate:
                _require(content == bot_text, 'paid_bot_text_changed')
                proven.append({'reservation_id': row['id'], 'charged_micro': row['charge_micro'],
                               'response_sha256': result['response_sha256'],
                               'gateway_result_sha256': workflow._hash(result)})
    _require(len(proven) == 1, 'paid_candidate_unproven')
    return proven[0]


def _admission(job, candidate, paid, files):
    """Admission is optional: a fresh proven reply can be presented for import."""
    path = Path(job['root']) / 'admitted.json'
    if not path.exists():
        files.missing(path)
        return {'state': 'awaiting_admission', 'proposal_digest': None}
    value = files.read(path)
    digest = value.get('proposal_digest')
    _require(value.get('job_sha256') == workflow._hash(job)
             and value.get('candidate_sha256') == workflow._hash(candidate)
             and workflow._hash(value.get('gateway_call')) == paid['gateway_result_sha256']
             and isinstance(digest, str) and len(digest) == 64
             and all(c in '0123456789abcdef' for c in digest)
             and value.get('tests_claimed') is False and value.get('enabled') is False,
             'admission_changed')
    return {'state': 'admitted', 'proposal_digest': digest}


def inspect_original(job_root, base, store, evidence_root=None):
    """Read the original stopped task only; never grant permission to re-dispatch.

    Successful reconciliation proves the original model reply, not acceptance,
    native trials or activation. Missing, changed or unknown evidence stays blocked.
    An optional receipt is append-only in a wholly new independent directory.
    """
    files = _Files()
    original_path = Path(job_root).absolute()
    root = original_path.resolve()
    result = {'schema': 1, 'kind': 'original_task_readonly_reconciliation', 'job_root': str(root),
              'state': 'blocked', 'can_dispatch': False, 'automatic_tasks': False,
              'upstream_started': False, 'api_calls': 0, 'reason_code': 'openmaus_reconcile_unknown',
              'reason': '原任务证据缺失、变化或作用未知，保持阻断。',
              'next_action': '仅可补充核对原任务证据；不得重复派发。'}
    protected = [root, Path(base).absolute(), Path(store).absolute(), Path(budget.DEFAULT_LEDGER).absolute()]
    try:
        _require(not task_history._linked(original_path), 'linked_job')
        job = dispatch.load_job(root, base, store)
        if 'retry_of' in job:
            protected.append(Path(job['retry_of']))
        intent, targets, stopped, runtime_proof = _binding(job, files)
        observation_paths = files.glob(root, 'observation-*.json')
        _require(1 <= len(observation_paths) <= 5, 'observation_missing_or_ambiguous')
        observations = {path: files.read(path) for path in observation_paths}
        returned, candidate = None, None
        if (root / 'returned.json').exists():
            returned = files.read(root / 'returned.json')
            observation_path = Path(returned['observation'])
            _require(observation_path.is_absolute() and observation_path in observations,
                     'returned_observation_changed')
        else:
            _require(len(observation_paths) == 1, 'observation_missing_or_ambiguous')
            observation_path = observation_paths[0]
        observation = observations[observation_path]
        _require(observation.get('targetType') == 'bot' and observation.get('targetId') == targets['bot_id']
                 and observation.get('taskId') == targets['task_id'] and observation.get('hasMore') is False,
                 'observation_identity_changed')
        target = observation.get('target', {})
        _require(target.get('id') == targets['bot_id'] and target.get('activeTaskId') == targets['task_id']
                 and target.get('busy') is False
                 and target.get('modelSelection') == {'instanceId': runtime.INSTANCE, 'model': runtime.MODEL},
                 'observation_target_changed')
        if returned is not None:
            candidate = returned['candidate']
            _require(returned.get('schema') == 1 and returned.get('job_sha256') == workflow._hash(job)
                     and returned.get('targets') == targets
                     and returned.get('observation') == str(observation_path)
                     and returned.get('observation_sha256') == files.files[observation_path]['sha256']
                     and returned.get('candidate_sha256') == workflow._hash(candidate)
                     and type(candidate) is dict
                     and set(candidate) == {'request_sha256', 'manifest', 'effect', 'test_plan'}
                     and candidate.get('request_sha256') == job['request_sha256']
                     and dispatch._settled_observation(observation)
                     and returned['messages'].get('taskId') == targets['task_id']
                     and returned['messages'].get('hasMore') is False
                     and returned['messages'].get('messages') == observation.get('messages'), 'returned_changed')
        else:
            files.missing(root / 'returned.json')
            _require(not files.glob(Path(intent['gateway_root']), 'call-*'), 'rejection_calls_unknown')
            dispatch._zero_paid_rejection(job)
        sent = _rpc(job, intent, targets, observation, observations, returned, files)
        with tempfile.TemporaryDirectory(prefix='jarvis-openmaus-reconcile-') as directory:
            persistent = _persistent(job, intent, targets, observation, sent, candidate, files, directory)
            if returned is not None:
                bot_texts = [message['text'] for message in returned['messages']['messages']
                             if message.get('role') == 'bot' and message.get('kind') == 'text']
                _require(len(bot_texts) == 1, 'returned_bot_text_ambiguous')
                paid = _paid(job, intent, candidate, bot_texts[0], stopped, files, directory)
                admission = _admission(job, candidate, paid, files)
            else:
                paid = None
                admission = {'state': 'not_applicable', 'proposal_digest': None}
        _require(dispatch.load_job(root, base, store) == job, 'job_changed_during_read')
        files.check()
        result.update(state='reconciled_completed' if returned is not None else 'reconciled_failed',
                      reason_code='openmaus_reconcile_original_reply_proven' if returned is not None
                          else 'openmaus_reconcile_explicit_rejection_preserved',
                      reason='原任务回包及付费账本已只读核对；未重新执行或启用候选。' if returned is not None
                          else '原任务明确零调用拒绝已核对；历史失败保留。',
                      next_action='查看原候选及已有审查、试运行证据；不得重复派发。' if returned is not None
                          else '查看原拒绝证据和已有续接记录；本入口不执行重试。',
                      persistent=persistent, runtime=runtime_proof, paid_call=paid,
                      admission=admission,
                      candidate_sha256=returned['candidate_sha256'] if returned is not None else None)
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, StopIteration,
            sqlite3.Error, RecursionError) as exc:
        code = str(exc)
        if code.startswith('openmaus_') and len(code) <= 140 and all(c.isascii() and (c.isalnum() or c == '_') for c in code):
            result['reason_code'] = code
    result['files'] = {str(path): proof for path, proof in files.files.items()}
    if evidence_root is not None:
        original_evidence = Path(evidence_root).absolute()
        evidence = original_evidence.resolve()
        _require(not task_history._linked(original_evidence) and not evidence.exists()
                 and not any(evidence == path or evidence.is_relative_to(path) or path.is_relative_to(evidence)
                             for path in protected), 'receipt_location_invalid')
        evidence.mkdir(parents=True, exist_ok=False)
        receipt = evidence / 'reconciliation.json'
        dispatch._new(receipt, result)
        result['receipt'] = str(receipt)
    return result
