"""A settled native-DSH boundary pause; no codec edits, UI actions or replay."""
from hashlib import sha256
import json
from pathlib import Path

from .computer import write_new
from .dsh_native_gateway import encoded


CLAIMS = Path(__file__).resolve().parents[1] / 'data/dsh-agent-desktop-resume-claims'


def _json(path):
    from .dsh_native_resume import _file
    value = json.loads(_file(Path(path)).decode('utf-8-sig'))
    if type(value) is not dict:
        raise ValueError('native_agent_pause_record_invalid')
    return value


def _inventory(root):
    from .dsh_native_resume import _tree
    root = Path(root)
    return {p.relative_to(root).as_posix(): {'sha256': h, 'size': p.stat().st_size,
                                          'mtime_ns': p.stat().st_mtime_ns}
            for p, h in _tree(root).items()}


def _same_prefix(root, inventory):
    from .dsh_native_resume import _file
    from .dsh_native_verification import guard_tree
    root = Path(root)
    guard_tree(root)
    for relative, expected in inventory.items():
        path = root / relative
        if (path.resolve() != path.absolute() or not path.is_relative_to(root)
                or sha256(_file(path)).hexdigest() != expected['sha256']
                or path.stat().st_size != expected['size'] or path.stat().st_mtime_ns != expected['mtime_ns']):
            raise ValueError('native_agent_pause_prefix_changed')


def _claim_path(source):
    return CLAIMS / (sha256(str(Path(source).resolve()).encode()).hexdigest() + '.json')


def _prompt_version(version):
    if type(version) is not int or version not in (1, 2):
        raise ValueError('native_agent_pause_prompt_version_invalid')
    return version


def _resume_claim(proof, child, prompt_version=1):
    prompt_version = _prompt_version(prompt_version)
    child = Path(child)
    claim = {'source': proof['source'], 'child': str(child),
             'writable_root': str(Path(proof['workspace']) / 'outputs' / ('continuation-' + child.name)),
             'request_sha256': proof['request_sha256']}
    if prompt_version == 2:
        claim['agent_desktop_resume_prompt_version'] = prompt_version
    return claim


def _single_generation(record, source):
    """The isolated pilot supports one continuation, never recursive ancestry."""
    proof = record.get('agent_desktop_resume')
    if proof is None:
        return
    ancestor = Path(proof.get('source', '')).absolute()
    if (ancestor.resolve() != ancestor or ancestor == Path(source)
            or ancestor.name != 'run'
            or _json(ancestor.parent / 'submission.json').get('agent_desktop_resume') is not None):
        raise ValueError('native_agent_pause_single_generation_only')


def capture_pause(gateway, request):
    """Called under the gateway lock before client/call/reserve allocation."""
    root = gateway.root.parent
    marker = root.parent / 'agent-desktop-pause-request.json'
    if not marker.exists():
        return
    from .dsh_native_tasks import _tools
    from .dsh_native_agent_desktop import inspect_agent_desktop
    config = _json(root / 'profile-input.json')
    if not config.get('agentDesktop') or gateway.blocked:
        raise ValueError('native_agent_pause_scope_invalid')
    _tools(root, Path(config['workspaceRoot']), agent_allow_unsealed=True)
    proof = inspect_agent_desktop(root, expected_config=config['agentDesktop'], allow_unsealed=True)
    if proof.get('ok') is False or proof.get('errors'):
        raise ValueError('native_agent_pause_pending_or_unknown')
    # Existing gateway verification proves every original model reservation is settled.
    for folder in gateway.root.glob('call-*'):
        gateway._cached(folder, folder.name.removeprefix('call-'))
    saved = {'schema': 1, 'kind': 'settled_tools_before_model', 'request': request,
             'request_sha256': sha256(encoded(request)).hexdigest(), 'marker': _json(marker),
             'completed_calls': gateway.calls, 'scope_sha256': sha256(encoded(config['agentDesktop'])).hexdigest(),
             'tools_prefix': {p.name: sha256(p.read_bytes()).hexdigest() for p in (root / 'tools').glob('*.json')},
             'automatic_replay': False}
    path = root / 'agent-desktop-pause.json'
    if path.exists():
        if _json(path) != saved:
            raise ValueError('native_agent_pause_boundary_changed')
    else:
        write_new(path, saved)
    raise ValueError('native_agent_desktop_paused_before_model')


def inspect_pause_source(source, *, depth=0):
    """Strictly inspect a closed source without starting native or model clients."""
    from .dsh_native_resume import _file, _tree
    from .dsh_native_tasks import NativeTaskStore, _calls, _tools
    from .dsh_native_agent_desktop import inspect_agent_desktop
    source = Path(source).absolute()
    if source.resolve() != source or depth > 4:
        raise ValueError('native_agent_pause_source_invalid')
    config, saved = _json(source / 'profile-input.json'), _json(source / 'agent-desktop-pause.json')
    supervisor = _json(source / 'supervisor-result.json')
    if (not config.get('agentDesktop') or config.get('readOnlyContinuation')
            or supervisor.get('timed_out') is not False or supervisor.get('exit_code') == 0
            or supervisor.get('owned_process_tree_closed') is not True
            or (source / 'gateway/blocked.json').exists() or (source / 'tools/blocked.json').exists()):
        raise ValueError('native_agent_pause_terminal_unproven')
    _single_generation(_json(source.parent / 'submission.json'), source)
    record = NativeTaskStore(source.parent.parent)._submission(source.parent.name)
    if record.get('agent_desktop_scope') is None or record['run_root'] != str(source):
        raise ValueError('native_agent_pause_submission_changed')
    marker = saved.get('marker', {})
    if (marker.get('schema') != 1 or marker.get('task_id') != record['id']
            or marker.get('run_root') != str(source)
            or marker.get('submission_sha256') != sha256(encoded(record)).hexdigest()):
        raise ValueError('native_agent_pause_marker_owner_changed')
    if (saved.get('kind') != 'settled_tools_before_model' or saved.get('schema') != 1
            or saved.get('automatic_replay') is not False
            or sha256(encoded(saved['request'])).hexdigest() != saved['request_sha256']
            or saved['marker'] != _json(source.parent / 'agent-desktop-pause-request.json')
            or saved['scope_sha256'] != sha256(encoded(config['agentDesktop'])).hexdigest()
            or saved['completed_calls'] != supervisor['model_calls']):
        raise ValueError('native_agent_pause_boundary_changed')
    for name, digest in saved['tools_prefix'].items():
        if Path(name).name != name or sha256(_file(source / 'tools' / name)).hexdigest() != digest:
            raise ValueError('native_agent_pause_tool_prefix_changed')
    if {p.name for p in (source / 'tools').glob('*.intent.json')} != {name for name in saved['tools_prefix'] if name.endswith('.intent.json')}:
        raise ValueError('native_agent_pause_action_after_boundary')
    actor = inspect_agent_desktop(source, expected_config=config['agentDesktop'])
    if actor.get('ok') is False or actor.get('errors'):
        raise ValueError('native_agent_pause_actor_unproven')
    workspace = Path(config['workspaceRoot']).resolve()
    artifacts, sessions = _tools(source, workspace)
    session_events = {json.loads(line)['sessionId'] for line in _file(source / 'stdout.jsonl').decode('utf-8').splitlines()
                      if json.loads(line).get('type') == 'session'}
    if len(session_events) != 1 or sessions - session_events:
        raise ValueError('native_agent_pause_session_changed')
    session = session_events.pop()
    session_files = _tree(source / 'home/sessions')
    logs = [p for p in session_files if p.name == 'session.v4.jsonl.zstd']
    if len(logs) != 1 or logs[0].parent.name != session:
        raise ValueError('native_agent_pause_session_log_invalid')
    previous = None
    if record.get('agent_desktop_resume'):
        previous = inspect_pause_source(record['agent_desktop_resume']['source'], depth=depth + 1)
    local = (_calls(source, supervisor, expected_history=previous['history'] if previous else None,
                    allow_native_compaction=previous is not None)
             if supervisor['model_calls'] else {'model_calls': 0, 'paid_calls': 0, 'total_tokens': 0, 'charged_micro': 0})
    metrics = dict(local)
    metrics['elapsed_seconds'] = supervisor['elapsed_seconds']
    if previous:
        for key in metrics:
            metrics[key] += previous['metrics'].get(key, 0)
        combined = {a['path']: a for a in previous['artifacts']}
        combined.update({a['path']: a for a in artifacts})
        artifacts = list(combined.values())
    transport = _json(source / 'gateway/transport.json')
    remaining = transport['max_calls'] - local['model_calls']
    seconds = int(record['seconds'] - supervisor['elapsed_seconds'])
    if remaining < 1 or seconds < 1:
        raise ValueError('native_agent_pause_budget_exhausted')
    return {'schema': 1, 'kind': 'agent_desktop_pause', 'source': str(source), 'workspace': str(workspace),
            'session_id': session, 'history': [m for m in saved['request']['messages'] if m.get('role') != 'system'],
            'request_sha256': saved['request_sha256'], 'scope': record['agent_desktop_scope'],
            'max_calls': remaining, 'seconds': seconds, 'metrics': metrics, 'artifacts': artifacts,
            'files': _inventory(source), 'workspace_prefix': _inventory(workspace),
            'session_files': [p.relative_to(source).as_posix() for p in session_files],
            'completed_semantic_keys': actor.get('completed_semantic_keys', []),
            **({'calculator_previous': actor['calculator_previous']} if record['agent_desktop_scope'].get('schema') == 3 else {})}


def verify_pause_proof(proof):
    source = Path(proof['source'])
    _same_prefix(source, proof['files'])
    _same_prefix(Path(proof['workspace']), proof['workspace_prefix'])
    fresh = inspect_pause_source(source)
    if set(fresh['files']) != set(proof['files']):
        raise ValueError('native_agent_pause_run_inventory_changed')
    keys = ('session_id', 'request_sha256', 'scope', 'history', 'max_calls', 'seconds', 'metrics', 'artifacts',
            'completed_semantic_keys', 'session_files')
    if proof['scope'].get('schema') == 3:
        keys += ('calculator_previous',)
    if any(fresh[key] != proof[key] for key in keys):
        raise ValueError('native_agent_pause_source_changed')
    # Existing source files are immutable; only this registered child's output prefix may be added.
    extras = set(fresh['workspace_prefix']) - set(proof['workspace_prefix'])
    if extras:
        claim = _json(_claim_path(source))
        child = Path(claim['child'])
        allowed = Path(proof['workspace']) / 'outputs' / ('continuation-' + child.name)
        version = _prompt_version(claim.get('agent_desktop_resume_prompt_version', 1))
        if (child.resolve() != child.absolute() or child.parent != source.parent.parent
                or claim != _resume_claim(proof, child, version)):
            raise ValueError('native_agent_pause_claim_changed')
        if any(not (Path(proof['workspace']) / name).is_relative_to(allowed) for name in extras):
            raise ValueError('native_agent_pause_workspace_addition_unapproved')
    return fresh


def resume_prompt(task, workspace, writable_root, version=1):
    version = _prompt_version(version)
    relative = Path(writable_root).relative_to(Path(workspace)).as_posix()
    if version == 2:
        return ('继续同一原任务的未完成部分；复用原会话中已核验的窗口捕获、动作回执和已写成果，已完成作用不得重放。'
                '仅当剩余桌面步骤确实需要新引用或当前证据时，才对原批准窗口取新快照；仅剩文件收尾时不再观察桌面。'
                '\n原任务：' + task + '\n已经写出的报告只用read读回核验，不重写、不覆盖。'
                '仅在未完成部分确实需要新成果时，才保存到 ' + relative + '/，不能覆盖任何旧文件。'
                '原会话中已有输入、捕获、进度和成果仍可读取。完成后说明实际结果；新写成果须read读回。')
    return ('继续同一原任务的未完成部分；此前已完成作用不得重放，先用新快照只读核对当前窗口。'
            '\n原任务：' + task + '\n本次新成果只能保存到 ' + relative + '/，不能覆盖任何旧文件。'
            '原会话中已有输入/进度仍可读取。完成后read读回新成果并说明实际结果。')


def register_resume(proof, child_folder, prompt_version=1):
    prompt_version = _prompt_version(prompt_version)
    verify_pause_proof(proof)
    child_folder = Path(child_folder).resolve()
    writable = Path(proof['workspace']) / 'outputs' / ('continuation-' + child_folder.name)
    if child_folder == Path(proof['source']).parent or writable.exists():
        raise ValueError('native_agent_pause_destination_invalid')
    CLAIMS.mkdir(parents=True, exist_ok=True)
    write_new(_claim_path(proof['source']), _resume_claim(proof, child_folder, prompt_version))
    writable.mkdir(parents=True)
    return writable


def materialize_pause(proof, destination):
    from .dsh_native_resume import _file
    verify_pause_proof(proof)
    destination = Path(destination).resolve()
    claim = _json(_claim_path(proof['source']))
    if claim['child'] != str(destination.parent) or destination == Path(proof['source']):
        raise ValueError('native_agent_pause_claim_changed')
    if (destination / 'home/agent-desktop').exists():
        raise ValueError('native_agent_pause_destination_home_not_fresh')
    for relative in proof['session_files']:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(_file(Path(proof['source']) / relative))
    # Native refs are per-home and must be observed afresh. Let the upstream
    # binary create its own private DACL; copying with shutil inherits a broad
    # ACL and is correctly rejected by upstream. The original SDK session and
    # all tool-output history above are still copied byte for byte.
    write_new(destination / 'agent-desktop-continuation.json', proof)


def validate_resume_record(record, folder):
    prompt_version = _prompt_version(record.get('agent_desktop_resume_prompt_version', 1))
    _single_generation(record, Path(folder) / 'run')
    proof = record['agent_desktop_resume']
    if Path(proof.get('source', '')).parent == Path(folder):
        raise ValueError('native_agent_pause_cycle')
    verify_pause_proof(proof)
    folder = Path(folder)
    expected_writable = Path(proof['workspace']) / 'outputs' / ('continuation-' + record['id'])
    claim = _json(_claim_path(proof['source']))
    prompt = resume_prompt(record['task'], proof['workspace'], expected_writable, version=prompt_version)
    if (record['workspace'] != proof['workspace'] or record['task'] != proof['scope']['task']
            or record.get('agent_desktop_scope') != proof['scope'] or record.get('inputs') != []
            or record.get('source_run') != proof['source'] or record.get('source_kind') != 'agent_desktop_pause'
            or record.get('source_artifacts') != proof['artifacts']
            or record.get('agent_desktop_writable_root') != str(expected_writable)
            or claim.get('child') != str(folder) or claim.get('writable_root') != str(expected_writable)
            or claim != _resume_claim(proof, folder, prompt_version)
            or record.get('max_calls') != proof['max_calls'] or record.get('seconds') != proof['seconds']
            or (folder / 'task.txt').read_text('utf-8-sig') != prompt):
        raise ValueError('native_agent_pause_resume_binding_changed')
    return proof
