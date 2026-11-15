"""One settled native-SDK continuation over append-only executor journals.

No interrupted/unknown action is made eligible here. The native SDK owns the
conversation; OfficeSession and DirectDesktopSession own their effect journals.
"""
from hashlib import sha256
from pathlib import Path
import json

from .computer import write_new
from .dsh_native_gateway import encoded
from .dsh_native_agent_pause import _inventory, _same_prefix
from .dsh_native_resume import _file, _tree


CLAIMS = Path(__file__).resolve().parents[1] / 'data/dsh-unified-resume-claims'


def _read(path):
    value = json.loads(_file(Path(path)).decode('utf-8-sig'))
    if type(value) is not dict:
        raise ValueError('native_task_unified_pause_record_invalid')
    return value


def _claim_path(source):
    return CLAIMS / (sha256(str(Path(source).resolve()).encode()).hexdigest() + '.json')


def _claim(proof, child):
    return {'schema': 1, 'source': proof['source'], 'child': str(child),
            'request_sha256': proof['request_sha256'],
            'writable_root': str(Path(proof['workspace']) / 'outputs' / ('continuation-' + child.name))}


def capture_pause(gateway, request):
    """Only at a fully-settled tool boundary, before allocating another call."""
    root = gateway.root.parent
    marker_path = root.parent / 'unified-pause-request.json'
    if not marker_path.exists() and not gateway.unified.is_pause_requested():
        return
    if not marker_path.exists() or gateway.blocked:
        raise ValueError('native_task_unified_pause_marker_required')
    from .dsh_native_tasks import _tools
    gateway.unified.seal()
    config = _read(root / 'profile-input.json')
    _tools(root, Path(config['workspaceRoot']))
    for folder in gateway.root.glob('call-*'):
        gateway._cached(folder, folder.name.removeprefix('call-'))
    saved = {'schema': 1, 'kind': 'settled_tools_before_model', 'request': request,
             'request_sha256': sha256(encoded(request)).hexdigest(),
             'marker': _read(marker_path), 'completed_calls': gateway.calls,
             'binding_sha256': sha256(encoded(_read(root / 'unified-binding.json'))).hexdigest(),
             'tools_prefix': {p.name: sha256(_file(p)).hexdigest() for p in (root / 'tools').glob('*.json')},
             'automatic_replay': False}
    target = root / 'unified-pause.json'
    if target.exists():
        if _read(target) != saved:
            raise ValueError('native_task_unified_pause_boundary_changed')
    else:
        write_new(target, saved)
    raise ValueError('native_task_unified_paused_before_model')


def inspect_pause_source(source):
    from .dsh_native_tasks import NativeTaskStore, _tools, _calls, _inspect_unified_permissions
    from .dsh_native_unified import inspect_unified
    source = Path(source).absolute()
    if source.resolve() != source or source.name != 'run':
        raise ValueError('native_task_unified_pause_source_invalid')
    record = NativeTaskStore(source.parent.parent)._submission(source.parent.name)
    if record.get('unified_resume') is not None:
        raise ValueError('native_task_unified_single_generation_only')
    config = _read(source / 'profile-input.json')
    _inspect_unified_permissions(source, config, record)
    saved = _read(source / 'unified-pause.json')
    supervisor = _read(source / 'supervisor-result.json')
    marker = {'schema': 1, 'id': record['id'], 'run_root': str(source),
              'submission_sha256': sha256(encoded(record)).hexdigest()}
    if (not record.get('unified_scope') or record['run_root'] != str(source)
            or not config.get('unifiedScope') or config.get('readOnlyContinuation')
            or supervisor.get('timed_out') is not False or supervisor.get('exit_code') == 0
            or supervisor.get('owned_process_tree_closed') is not True
            or (source / 'gateway/blocked.json').exists() or (source / 'tools/blocked.json').exists()
            or saved.get('schema') != 1 or saved.get('kind') != 'settled_tools_before_model'
            or saved.get('automatic_replay') is not False or saved.get('marker') != marker
            or _read(source.parent / 'unified-pause-request.json') != marker
            or saved.get('completed_calls') != supervisor['model_calls']
            or sha256(encoded(saved['request'])).hexdigest() != saved['request_sha256']
            or saved['binding_sha256'] != sha256(encoded(_read(source / 'unified-binding.json'))).hexdigest()):
        raise ValueError('native_task_unified_pause_unproven')
    actual = {p.name: sha256(_file(p)).hexdigest() for p in (source / 'tools').glob('*.json')}
    if actual != saved['tools_prefix']:
        raise ValueError('native_task_unified_action_after_boundary')
    actor = inspect_unified(source, expected_scope=record['unified_scope'])
    workspace = Path(config['workspaceRoot']).resolve()
    artifacts, sessions = _tools(source, workspace)
    events = [json.loads(line) for line in _file(source / 'stdout.jsonl').decode().splitlines()]
    session_ids = {event['sessionId'] for event in events if event.get('type') == 'session'}
    if len(session_ids) != 1 or sessions - session_ids:
        raise ValueError('native_task_unified_pause_session_changed')
    session = session_ids.pop()
    session_files = _tree(source / 'home/sessions')
    logs = [p for p in session_files if p.name == 'session.v4.jsonl.zstd']
    if len(logs) != 1 or logs[0].parent.name != session:
        raise ValueError('native_task_unified_pause_session_log_invalid')
    metrics = _calls(source, supervisor)
    metrics['elapsed_seconds'] = supervisor['elapsed_seconds']
    remaining = record['max_calls'] - metrics['model_calls']
    seconds = int(record['seconds'] - supervisor['elapsed_seconds'])
    if remaining < 1 or seconds < 1:
        raise ValueError('native_task_unified_pause_budget_exhausted')
    return {'schema': 1, 'kind': 'unified_pause', 'source': str(source), 'workspace': str(workspace),
            'session_id': session, 'history': [m for m in saved['request']['messages'] if m.get('role') != 'system'],
            'request_sha256': saved['request_sha256'], 'scope': record['unified_scope'],
            'max_calls': remaining, 'seconds': seconds, 'metrics': metrics, 'artifacts': artifacts,
            'files': _inventory(source), 'workspace_prefix': _inventory(workspace),
            'session_files': [p.relative_to(source).as_posix() for p in session_files],
            'executor_task_root': record['executor_task_root'],
            'original_executor_prompt': record['original_executor_prompt'], 'executor_prefix': actor['prefix']}


def verify_pause_proof(proof):
    _same_prefix(Path(proof['source']), proof['files'])
    _same_prefix(Path(proof['workspace']), proof['workspace_prefix'])
    fresh = inspect_pause_source(proof['source'])
    if set(fresh) != set(proof) or any(fresh[k] != proof[k] for k in proof if k != 'workspace_prefix'):
        raise ValueError('native_task_unified_pause_source_changed')
    extras = set(fresh['workspace_prefix']) - set(proof['workspace_prefix'])
    if extras:
        claim = _read(_claim_path(proof['source']))
        child = Path(claim['child'])
        allowed = Path(proof['workspace']) / 'outputs' / ('continuation-' + child.name)
        if (child.resolve() != child.absolute() or child.parent != Path(proof['source']).parent.parent
                or claim != _claim(proof, child)
                or any(not (Path(proof['workspace']) / name).is_relative_to(allowed) for name in extras)):
            raise ValueError('native_task_unified_pause_workspace_addition_unapproved')
    return fresh


def resume_prompt(task, workspace, writable_root):
    relative = Path(writable_root).relative_to(Path(workspace)).as_posix()
    return ('继续同一任务未完成部分，先用office_observe读取恢复后的当前副本和剩余可编辑位置。'
            '已完成的Word/Excel位置和Windows操作不得重放；引用失效时才重新观察目标窗口。'
            '未知作用不能重试。只剩文件核对时不要重新观察桌面。\n原任务：' + task +
            '\n已有成果复用，报告不得覆盖；需要新报告时只写 ' + relative + '/ 并read读回。')


def register_resume(proof, folder):
    verify_pause_proof(proof)
    folder = Path(folder).resolve()
    if folder.exists() or folder.parent != Path(proof['source']).parent.parent:
        raise ValueError('native_task_unified_pause_destination_invalid')
    writable = Path(proof['workspace']) / 'outputs' / ('continuation-' + folder.name)
    if writable.exists():
        raise ValueError('native_task_unified_pause_destination_invalid')
    CLAIMS.mkdir(parents=True, exist_ok=True)
    write_new(_claim_path(proof['source']), _claim(proof, folder))
    writable.mkdir(parents=True)
    return writable


def materialize_pause(proof, destination):
    verify_pause_proof(proof)
    destination = Path(destination).resolve()
    if _read(_claim_path(proof['source'])) != _claim(proof, destination.parent):
        raise ValueError('native_task_unified_pause_claim_changed')
    for relative in proof['session_files']:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(_file(Path(proof['source']) / relative))
    write_new(destination / 'unified-continuation.json', proof)


def validate_resume_record(record, folder):
    proof = record['unified_resume']
    folder = Path(folder).absolute()
    if folder.parent != Path(proof['source']).parent.parent or folder == Path(proof['source']).parent:
        raise ValueError('native_task_unified_pause_cycle')
    verify_pause_proof(proof)
    writable = Path(proof['workspace']) / 'outputs' / ('continuation-' + record['id'])
    if (record.get('unified_scope') != proof['scope'] or record.get('task') != proof['scope']['task']
            or record.get('workspace') != proof['workspace'] or record.get('inputs') != []
            or record.get('source_run') != proof['source'] or record.get('source_kind') != 'unified_pause'
            or record.get('source_artifacts') != proof['artifacts']
            or record.get('unified_writable_root') != str(writable)
            or record.get('executor_task_root') != proof['executor_task_root']
            or record.get('original_executor_prompt') != proof['original_executor_prompt']
            or record.get('max_calls') != proof['max_calls'] or record.get('seconds') != proof['seconds']
            or _read(_claim_path(proof['source'])) != _claim(proof, folder)
            or _file(folder / 'task.txt').decode('utf-8-sig') != resume_prompt(record['task'], proof['workspace'], writable)):
        raise ValueError('native_task_unified_pause_binding_changed')
    return proof
