"""Clone a proven interrupted native session for one read-only continuation.

The failed parent stays immutable. This is not permission to retry its tools or
to recover a pending/unknown model call. The official DSH runner owns resume.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .computer import write_new
from .dsh_native_gateway import encoded
from .dsh_native_recovery import inspect_recovery_source
from .model import CloudClient
from .dsh_model import ledger_proof
from .openai_profile import MODEL


CLAIMS = Path(__file__).resolve().parents[1] / 'data/dsh-native-183/continuation-claims'
TASK = ('继续原任务的只读收尾。已完成的工具操作和已保存文件必须复用，不重做写入、'
        '网页导航或Windows操作。可以读取现有成果核对并报告结果；若仍需新的外部作用，'
        '明确说明未完成部分。原失败记录保留，不把本次只读续接说成原任务没有失败。')


def _file(path):
    from .dsh_native_verification import guard_file
    guard_file(path)
    if (path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
            or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024):
        raise ValueError('native_resume_file_invalid')
    return path.read_bytes()


def _json(path):
    return json.loads(_file(path).decode('utf-8'))


def _tree(directory):
    from .dsh_native_verification import guard_tree
    guard_tree(directory)
    pending, files = [directory], {}
    while pending:
        path = pending.pop()
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise ValueError('native_resume_link_rejected')
        if path.is_dir():
            pending.extend(path.iterdir())
        else:
            files[path] = sha256(_file(path)).hexdigest()
        if len(pending) + len(files) > 1000:
            raise ValueError('native_resume_inventory_limit')
    return files


def inspect_resume_source(source):
    source = Path(source).absolute()
    if source.resolve() != source or (source / 'continuation.json').exists():
        raise ValueError('native_resume_source_or_chain_invalid')
    proof = inspect_recovery_source(source / 'gateway')
    if proof['production'] is not True:
        raise ValueError('native_resume_production_required')
    transport = _json(source / 'gateway/transport.json')
    limit = transport.get('max_calls')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('native_resume_call_budget_invalid')
    remaining = min(3, limit - proof['completed_calls'] - 1)
    if remaining < 1:
        raise ValueError('native_resume_call_budget_exhausted')
    config = _json(source / 'profile-input.json')
    if config.get('officeTools'):
        raise ValueError('native_resume_office_source_not_supported')
    if config.get('browserInteraction'):
        raise ValueError('native_resume_web_interaction_source_not_supported')
    supervisor = _json(source / 'supervisor-result.json')
    if (config.get('profile') != 'headless' or config.get('model') != MODEL
            or config.get('readOnlyContinuation') or supervisor.get('exit_code') == 0
            or supervisor.get('timed_out') is not False
            or supervisor.get('owned_process_tree_closed') is not True):
        raise ValueError('native_resume_terminal_required')
    workspace = Path(config['workspaceRoot'])
    if workspace.resolve() != workspace or not workspace.is_dir():
        raise ValueError('native_resume_workspace_changed')
    session_ids = {e['sessionId'] for line in _file(source / 'stdout.jsonl').decode('utf-8').splitlines()
                   if (e := json.loads(line)).get('type') == 'session'}
    if len(session_ids) != 1:
        raise ValueError('native_resume_session_ambiguous')
    session = session_ids.pop()
    if not isinstance(session, str) or not re.fullmatch(r'session-[a-zA-Z0-9-]{1,100}', session):
        raise ValueError('native_resume_session_invalid')
    tools, artifacts = source / 'tools', {}
    if (tools / 'blocked.json').exists():
        raise ValueError('native_resume_unknown_tool')
    for path in tools.glob('*.intent.json'):
        intent = _json(path)
        result = _json(path.with_name(path.name.replace('.intent.', '.result.')))
        final = _json(path.with_name(path.name.replace('.intent.', '.final.')))
        if (intent.get('session_id') != session or result.get('unknown') is not False
                or final.get('unknown') is not False or final['result'].get('isError')
                or final['result'] != result['result']):
            raise ValueError('native_resume_tool_not_complete')
        if intent['name'] == 'edit':
            raise ValueError('native_resume_edit_artifact_proof_unavailable')
        if intent['name'] == 'write':
            target = (workspace / intent['arguments']['file_path']).absolute()
            content = intent['arguments']['content'].encode('utf-8')
            if (target.resolve() != target or not target.is_relative_to(workspace)
                    or str(target) in artifacts or _file(target) != content):
                raise ValueError('native_resume_written_artifact_changed')
            artifacts[str(target)] = sha256(content).hexdigest()
    if not artifacts:
        raise ValueError('native_resume_no_completed_written_artifact')
    client = CloudClient()
    for path in (source / 'gateway').glob('call-*/response.json'):
        client.last_call = _json(path)['ledger']
        ledger_proof(client)
    session_files = _tree(source / 'home/sessions')
    logs = [p for p in session_files if p.name == 'session.v4.jsonl.zstd']
    if len(logs) != 1 or logs[0].parent.name != session:
        raise ValueError('native_resume_session_log_invalid')
    files = {source / name: sha256(_file(source / name)).hexdigest() for name in
             ('profile-input.json', 'supervisor-result.json', 'stdout.jsonl')}
    files.update(_tree(source / 'gateway'))
    files.update(_tree(tools))
    files.update(session_files)
    return {'schema': 1, 'source': str(source), 'workspace': str(workspace), 'session_id': session,
        'request_sha256': proof['request_sha256'], 'completed_calls': proof['completed_calls'],
        'max_calls': remaining, 'history': [m for m in proof['request']['messages'] if m.get('role') != 'system'],
        'files': {p.relative_to(source).as_posix(): digest for p, digest in files.items()},
        'session_files': [p.relative_to(source).as_posix() for p in session_files],
        'artifacts': artifacts, 'scope': 'read_only', 'task': TASK}


def continuation_destination(proof):
    """Keep the native session layout within Windows' ordinary path limit."""
    source = Path(proof['source'])
    destination = source.with_name(source.name + '-readonly')
    if os.name == 'nt' and any(len(str(destination / p)) >= 260 for p in proof['session_files']):
        destination = source.with_name('r')
    if os.name == 'nt' and any(len(str(destination / p)) >= 260 for p in proof['session_files']):
        raise ValueError('native_resume_destination_path_limit')
    return destination


def materialize_resume(proof, destination):
    source, destination = Path(proof['source']), Path(destination).resolve()
    if destination.is_relative_to(source) or (destination / 'continuation.json').exists():
        raise ValueError('native_resume_destination_invalid')
    if os.name == 'nt' and any(len(str(destination / p)) >= 260 for p in proof['session_files']):
        raise ValueError('native_resume_destination_path_limit')
    # Recheck source just before claiming and copying; additions also invalidate it.
    if inspect_resume_source(source) != proof:
        raise ValueError('native_resume_source_changed')
    fingerprint = sha256(encoded({k: proof[k] for k in ('session_id', 'request_sha256', 'workspace')})).hexdigest()
    CLAIMS.mkdir(parents=True, exist_ok=True)
    write_new(CLAIMS / (fingerprint + '.json'), {'source': str(source), 'destination': str(destination),
        'request_sha256': proof['request_sha256'], 'automatic_replay': False})
    for relative in proof['session_files']:
        raw = _file(source / relative)
        if sha256(raw).hexdigest() != proof['files'][relative]:
            raise ValueError('native_resume_source_changed')
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(raw)
    write_new(destination / 'continuation.json', proof)
