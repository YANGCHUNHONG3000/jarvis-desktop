"""Run a fresh official DSH profile with the shared Jarvis model transport.

Default Jarvis UI and prior DSH trials are unchanged. A run directory is never
reused. Proven preflight interruptions may have one new read-only continuation.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from agent_service.computer import write_new
from agent_service.dsh_native_gateway import NativeGateway, serve
from agent_service.process import WindowsJob


ROOT = Path(__file__).resolve().parent


def load_web_scope(path, prompt, root, hosts):
    """Only the actual claimed task may grant the new browser interaction mode."""
    from hashlib import sha256
    from agent_service.dsh_native_tasks import NativeTaskStore
    from agent_service import dsh_native_scope as capability
    from agent_service.dsh_native_gateway import encoded
    path = Path(path).absolute()
    if path.name != 'web-scope.json' or path.resolve() != path or root != path.parent / 'run':
        raise ValueError('native_web_scope_location_invalid')
    record = NativeTaskStore(path.parent.parent)._submission(path.parent.name)
    claim = json.loads((path.parent / 'execution-claim.json').read_text('utf-8'))
    scope = record.get('capability_scope')
    if (not scope or scope.get('web_interaction') is not True or record['run_root'] != str(root)
            or claim.get('id') != record['id'] or claim.get('automatic_replay') is not False
            or claim.get('submission_sha256') != sha256(encoded(record)).hexdigest()
            or Path(record['task_file']).read_text('utf-8-sig') != prompt
            or scope['browser_hosts'] != hosts
            or json.loads(path.read_text('utf-8')) != capability.frozen_web_scope(scope, prompt)):
        raise ValueError('native_web_scope_owner_changed')
    return capability.validate_scope(scope, record['task'], live=True)


def environment(home, token):
    names = {'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'COMSPEC', 'PROGRAMFILES',
             'PROGRAMFILES(X86)', 'PROGRAMDATA'}
    result = {key: value for key, value in os.environ.items() if key.upper() in names}
    for name in ('tmp', 'AppData/Roaming', 'AppData/Local'):
        (home / name).mkdir(parents=True, exist_ok=True)
    result.update(DSH_HOME=str(home), HOME=str(home), USERPROFILE=str(home),
        APPDATA=str(home / 'AppData/Roaming'), LOCALAPPDATA=str(home / 'AppData/Local'),
        TEMP=str(home / 'tmp'), TMP=str(home / 'tmp'), DSH_TELEMETRY_DISABLED='1',
        JARVIS_DSH_LOCAL_TOKEN=token, NODE_NO_WARNINGS='1')
    return result


def load_agent_desktop_scope(path, prompt, root, workspace):
    from hashlib import sha256
    from agent_service.dsh_native_tasks import NativeTaskStore, _physical
    from agent_service.dsh_native_agent_desktop import frozen_scope
    from agent_service.dsh_native_gateway import encoded
    path, root, workspace = _physical(path), _physical(root), _physical(workspace)
    if path.name != 'agent-desktop-scope.json' or path.parent / 'run' != root:
        raise ValueError('agent_desktop_scope_owner_changed')
    record = NativeTaskStore(path.parent.parent)._submission(path.parent.name)
    claim = json.loads((path.parent / 'execution-claim.json').read_text('utf-8'))
    approval = record.get('agent_desktop_scope')
    if (approval is None or record['run_root'] != str(root) or record['workspace'] != str(workspace)
            or Path(record['task_file']).read_text('utf-8-sig') != prompt
            or claim.get('id') != record['id'] or claim.get('automatic_replay') is not False
            or claim.get('submission_sha256') != sha256(encoded(record)).hexdigest()
            or json.loads(path.read_text('utf-8-sig')) != frozen_scope(approval, prompt)):
        raise ValueError('agent_desktop_scope_owner_changed')
    return record, approval


def load_unified_scope(path, prompt, root, workspace, task_root):
    from hashlib import sha256
    from agent_service.dsh_native_tasks import NativeTaskStore, _physical
    from agent_service.dsh_native_unified import frozen_scope
    from agent_service.dsh_native_gateway import encoded
    from agent_service.dsh_native_scope import CLAIMS
    path, root, workspace, task_root = map(_physical, (path, root, workspace, task_root))
    if path.name != 'unified-scope.json' or path.parent / 'run' != root:
        raise ValueError('native_task_unified_scope_owner_changed')
    record = NativeTaskStore(path.parent.parent)._submission(path.parent.name)
    binding = frozen_scope(record['unified_scope'], record['original_executor_prompt'])

    def verify():
        saved = json.loads((path.parent / 'submission.json').read_text('utf-8-sig'))
        claim = json.loads((path.parent / 'execution-claim.json').read_text('utf-8-sig'))
        resource = json.loads((CLAIMS / ('native-' + record['id'] + '.json')).read_text('utf-8-sig'))
        case = json.loads((path.parent / 'case.json').read_text('utf-8-sig'))
        expected_case = {'windows': record['unified_scope']['windows']['windows'], 'office': record['unified_scope']['office']}
        if (saved != record or record['run_root'] != str(root) or record['workspace'] != str(workspace)
                or record['executor_task_root'] != str(task_root) or claim.get('id') != record['id']
                or claim.get('automatic_replay') is not False or claim.get('submission_sha256') != sha256(encoded(record)).hexdigest()
                or Path(record['task_file']).read_text('utf-8-sig') != prompt
                or json.loads(path.read_text('utf-8-sig')) != binding or case != expected_case
                or resource != {'output': str(path.parent), 'mode': 'dsh-native-scoped'}):
            raise ValueError('native_task_unified_scope_owner_changed')
        resumed = record.get('unified_resume')
        if resumed is not None:
            # A native request is already pending when its continuation guard
            # re-enters here. Verify immutable parent evidence only; scanning
            # the live shared executor journal would reject our own intent.
            from agent_service.dsh_native_unified_pause import _same_prefix, _read, _claim_path, _claim
            _same_prefix(Path(resumed['source']), resumed['files'])
            _same_prefix(Path(resumed['workspace']), resumed['workspace_prefix'])
            if _read(_claim_path(resumed['source'])) != _claim(resumed, path.parent):
                raise ValueError('native_task_unified_resume_claim_changed')
    verify()
    return record, binding, verify


def run(args):
    sessions = []
    try:
        return _run(args, sessions)
    finally:
        for session in reversed(sessions):
            session.close()


def _run(args, sessions):
    workspace, root, runtime = args.workspace.resolve(), args.run_root.resolve(), args.runtime.resolve()
    if not workspace.is_dir() or root.exists() or workspace.is_symlink():
        raise ValueError('fresh_run_and_existing_physical_workspace_required')
    root.mkdir(parents=True)
    resume_from = getattr(args, 'resume_from', None)
    resume = None
    if resume_from:
        from agent_service.dsh_native_resume import inspect_resume_source, materialize_resume
        if args.task_file or args.profile != 'headless' or args.browser_host or args.windows_scope or getattr(args, 'office_scope', None) or getattr(args, 'browser_interaction_scope', None) or getattr(args, 'unified_scope', None):
            raise ValueError('readonly_continuation_scope_required')
        resume = inspect_resume_source(resume_from)
        if Path(resume['workspace']) != workspace:
            raise ValueError('native_resume_workspace_changed')
        materialize_resume(resume, root)
        task = resume['task']
    else:
        if args.task_file is None:
            raise ValueError('task_file_required')
        task = args.task_file.read_text('utf-8-sig')
    if not task.strip():
        raise ValueError('task_required')
    unified, unified_record, unified_resume, unified_binding = None, None, None, None
    if getattr(args, 'unified_scope', None):
        if (args.browser_host or args.windows_scope or getattr(args, 'office_scope', None)
                or getattr(args, 'browser_interaction_scope', None) or getattr(args, 'agent_desktop_scope', None)
                or resume or args.profile != 'headless' or getattr(args, 'executor_task_root', None) is None):
            raise ValueError('native_task_unified_scope_exclusive')
        unified_record, unified_binding, verify = load_unified_scope(args.unified_scope, task, root, workspace, args.executor_task_root)
        if getattr(args, 'unified_resume_from', None):
            from agent_service.dsh_native_unified_pause import materialize_pause, verify_pause_proof
            unified_resume = unified_record.get('unified_resume')
            if not unified_resume or Path(unified_resume['source']) != args.unified_resume_from:
                raise ValueError('native_task_unified_resume_owner_changed')
            verify_pause_proof(unified_resume)
            materialize_pause(unified_resume, root)
        elif unified_record.get('unified_resume'):
            raise ValueError('native_task_unified_resume_required')
        from agent_service.dsh_native_unified import new_session
        unified = new_session(root, args.executor_task_root, unified_binding,
                              unified_record['original_executor_prompt'], verify=verify)
        sessions.append(unified)
    elif getattr(args, 'unified_resume_from', None) or getattr(args, 'executor_task_root', None):
        raise ValueError('native_task_unified_scope_required')
    agent_desktop, agent_record, agent_resume = None, None, None
    if getattr(args, 'agent_desktop_scope', None):
        if args.browser_host or args.windows_scope or getattr(args, 'office_scope', None) or getattr(args, 'browser_interaction_scope', None) or resume or args.profile != 'headless':
            raise ValueError('agent_desktop_scope_must_be_exclusive')
        agent_record, agent_scope = load_agent_desktop_scope(args.agent_desktop_scope, task, root, workspace)
        from agent_service.dsh_native_agent_desktop import new_session
        if getattr(args, 'agent_desktop_resume_from', None):
            from agent_service.dsh_native_agent_pause import materialize_pause, verify_pause_proof
            agent_resume = agent_record.get('agent_desktop_resume')
            if (not agent_resume or Path(agent_resume['source']) != args.agent_desktop_resume_from
                    or str(args.agent_desktop_writable_root) != agent_record.get('agent_desktop_writable_root')):
                raise ValueError('agent_desktop_resume_owner_changed')
            verify_pause_proof(agent_resume)
        elif agent_record.get('agent_desktop_resume'):
            raise ValueError('agent_desktop_resume_required')
        agent_desktop = new_session(root, agent_scope, agent_scope['task'])
        if agent_resume:
            materialize_pause(agent_resume, root)
            agent_desktop.seed_completed(agent_resume['completed_semantic_keys'], **({'calculator_previous': agent_resume.get('calculator_previous')} if agent_scope.get('schema') == 3 else {}))
    node = shutil.which('node')
    if not node:
        raise ValueError('node_required')
    cli = runtime / 'node_modules/@deepseek-ai/dsh/lib/bin.js'
    if not cli.is_file():
        raise ValueError('official_dsh_runtime_required')
    windows, windows_tools = None, []
    if args.windows_scope:
        from agent_service.dsh_direct import DirectDesktopSession, DIRECT_TOOL_SPECS
        scope = json.loads(args.windows_scope.read_text('utf-8-sig'))
        if scope['instruction'] != task:
            raise ValueError('window_scope_instruction_changed')
        windows = DirectDesktopSession(root / 'windows', task, scope['windows'], scope=scope)
        windows_tools = DIRECT_TOOL_SPECS
    office, office_tools = None, []
    if getattr(args, 'office_scope', None):
        if args.browser_host or args.windows_scope or args.profile != 'headless':
            raise ValueError('office_scope_must_be_exclusive')
        from agent_service.dsh_native_office import check_launch_owner, new_session, TOOLS
        frozen = json.loads(args.office_scope.read_text('utf-8-sig'))
        check_launch_owner(args.office_scope, frozen, task, root)
        office = new_session(root, frozen, task)
        office_tools = TOOLS
    if unified is not None:
        from agent_service.dsh_native_unified import OFFICE_TOOLS, WINDOWS_TOOLS
        office, windows = unified.office_handler, unified.windows_handler
        office_tools, windows_tools = OFFICE_TOOLS, WINDOWS_TOOLS
    web, interaction = None, None
    if getattr(args, 'browser_interaction_scope', None):
        if args.windows_scope or office is not None or args.profile != 'headless':
            raise ValueError('native_web_scope_must_be_exclusive')
        from agent_service.dsh_native_web import NativeWebTransport, interaction_config
        approved = load_web_scope(args.browser_interaction_scope, task, root, args.browser_host)
        interaction = interaction_config(approved['task'], approved['browser_hosts'], version=approved.get('web_policy_version', 1))
        web = NativeWebTransport(approved['browser_hosts'], approved['task'], root / 'web', version=approved.get('web_policy_version', 1))
    call_limit = min(args.max_calls, resume['max_calls']) if resume else args.max_calls
    gateway_options = {'unified': unified, 'input_policy': unified_record['input_policy']} if unified is not None else {}
    if agent_record is not None and 'input_policy' in agent_record:
        gateway_options['input_policy'] = agent_record['input_policy']
    gateway = NativeGateway(root / 'gateway', windows=windows, office=office, web=web, agent_desktop=agent_desktop, max_calls=call_limit,
        expected_history=unified_resume['history'] if unified_resume else agent_resume['history'] if agent_resume else resume['history'] if resume else None,
        **gateway_options)
    with serve(gateway) as url:
        config = {'profile': args.profile, 'runtimeRoot': str(runtime), 'workspaceRoot': str(workspace),
            'evidenceRoot': str(root / 'tools'), 'gatewayUrl': url,
            'tokenEnv': 'JARVIS_DSH_LOCAL_TOKEN', 'model': 'gpt-6.1-terra',
            'allowedBrowserHosts': args.browser_host, 'windowsTools': windows_tools,
            'readOnlyContinuation': bool(resume),
            'rpcTimeoutMs': 300000 if office else 90000 if windows else 30000,
            'browser': {'enabled': bool(args.browser_host), 'headless': True}}
        if office_tools:
            config['officeTools'] = office_tools
        if interaction is not None:
            config['browserInteraction'] = interaction
        if agent_desktop is not None:
            config['agentDesktop'] = agent_desktop.configuration()
        if unified is not None:
            from agent_service.dsh_native_unified import CONTRACT
            config['unifiedScope'] = CONTRACT
        if unified_resume:
            config['writableRoots'] = [unified_record['unified_writable_root']]
        if agent_resume:
            config['writableRoots'] = [agent_record['agent_desktop_writable_root']]
        if args.edge:
            config['browser']['executablePath'] = str(args.edge.resolve())
        write_new(root / 'profile-input.json', config)
        generator = ROOT / 'integrations/dsh-native/profile.mjs'
        env = environment(root / 'home', gateway.token)
        if web is not None:
            env['JARVIS_DSH_WEB_TOKEN'] = gateway.web_token
        generated = subprocess.run([node, str(generator), str(root / 'profile-input.json'), str(root / 'patch.json')],
            cwd=workspace, env=env, capture_output=True, text=True, encoding='utf-8', timeout=30)
        (root / 'profile-generation.log').write_text(generated.stdout + '\n' + generated.stderr, encoding='utf-8')
        if generated.returncode:
            raise ValueError('native_profile_generation_failed')
        command = [node, str(cli), '--profile', args.profile, '--patch', str(root / 'patch.json')]
        if args.dump_config:
            command += ['--dump-config']
        elif args.profile == 'headless':
            command += ['--json', '--permission-mode', 'workspace-write', '--approval-policy', 'never', '-']
            if unified_resume or agent_resume or resume:
                command += ['--session-id', (unified_resume or agent_resume or resume)['session_id']]
        else:
            command += ['--no-open', '--host', '127.0.0.1', '--port', '0']
        launch = {'command': command, 'workspace': str(workspace),
            'automatic_tasks': False, 'default_entry_changed': False, 'task': task,
            'continuation_source': unified_resume['source'] if unified_resume else str(resume_from) if resume else None,
            'production_model': 'existing CloudClient', 'scope': 'isolated home/workspace; not an OS VM'}
        if unified is not None:
            launch.update(unified_scope=unified_binding, executor_task_root=unified_record['executor_task_root'])
        write_new(root / 'launch.json', launch)
        start = time.monotonic()
        job, process, timed_out = None, None, False
        with (root / 'stdout.jsonl').open('w', encoding='utf-8') as out, (root / 'stderr.log').open('w', encoding='utf-8') as err:
            try:
                process = subprocess.Popen(command, cwd=workspace, env=env, stdin=subprocess.PIPE,
                    stdout=out, stderr=err, text=True, encoding='utf-8',
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                if os.name == 'nt':
                    job = WindowsJob(process)
                try:
                    process.communicate(task if args.profile == 'headless' and not args.dump_config else '', timeout=args.seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    gateway.block('supervisor_timeout_no_replay')
            finally:
                if job:
                    job.close()
                if process and process.poll() is None:
                    process.kill()
                if process:
                    process.wait(timeout=10)
        if (agent_desktop is not None
                and ((root / 'agent-desktop-pause.json').exists()
                     or (root / 'agent-desktop/safe-stop.json').exists())
                and not gateway.blocked
                and not timed_out and process is not None and process.poll() is not None
                and not (root / 'agent-desktop/seal.json').exists()):
            agent_desktop.tool_call({'phase': 'final'})
        if unified is not None and not gateway.blocked and not timed_out and process is not None and process.poll() is not None:
            try:
                unified.health()
                unified.seal()
            except Exception:
                gateway.block('unified_final_verification_failed')
        result = {'exit_code': process.returncode, 'elapsed_seconds': round(time.monotonic() - start, 3),
            'timed_out': timed_out, 'model_calls': gateway.calls, 'blocked': gateway.blocked,
            'run_root': str(root), 'task_success': 'requires independent artifact and tool evidence checks',
            'owned_process_tree_closed': bool(job), 'default_entry_changed': False}
        write_new(root / 'supervisor-result.json', result)
        print(json.dumps(result, ensure_ascii=False))
    if (not resume and unified is None and agent_desktop is None and office is None and web is None and not args.dump_config and args.profile == 'headless'
            and process.returncode and not timed_out):
        from argparse import Namespace
        from agent_service.dsh_native_resume import inspect_resume_source, continuation_destination
        # Eligibility inspection is read-only. A paid/unknown interruption or
        # old schema failure never gains a child. Parent result remains intact.
        try:
            continuation_proof = inspect_resume_source(root)
            child = continuation_destination(continuation_proof)
        except Exception as exc:
            write_new(root / 'continuation-unavailable.json', {'code': type(exc).__name__,
                'reason': 'source_not_proven_safe_for_readonly_continuation', 'actions_replayed': False})
        else:
            options = dict(vars(args), run_root=child, task_file=None, resume_from=root,
                browser_host=[], edge=None, windows_scope=None, office_scope=None, browser_interaction_scope=None,
                max_calls=min(3, max(0, args.max_calls - gateway.calls)), seconds=min(args.seconds, 180))
            if options['max_calls'] < 1:
                write_new(root / 'continuation-unavailable.json', {'reason': 'trial_call_budget_exhausted'})
            else:
                code = run(Namespace(**options))
                write_new(root / 'automatic-continuation.json', {'parent_exit_code': process.returncode,
                    'child': str(child), 'child_exit_code': code, 'scope': 'read_only',
                    'parent_changed_to_success': False, 'task_success': 'requires artifact and remaining-goal verification'})
                return code
    return 1 if timed_out or process.returncode or gateway.blocked else 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--run-root', type=Path, required=True)
    p.add_argument('--task-file', type=Path)
    p.add_argument('--resume-from', type=Path)
    p.add_argument('--runtime', type=Path, default=ROOT / 'data/dsh-native-182/runtime')
    p.add_argument('--profile', choices=['headless', 'web'], default='headless')
    p.add_argument('--browser-host', action='append', default=[])
    p.add_argument('--edge', type=Path)
    p.add_argument('--windows-scope', type=Path)
    p.add_argument('--office-scope', type=Path)
    p.add_argument('--browser-interaction-scope', type=Path)
    p.add_argument('--agent-desktop-scope', type=Path)
    p.add_argument('--agent-desktop-resume-from', type=Path)
    p.add_argument('--agent-desktop-writable-root', type=Path)
    p.add_argument('--unified-scope', type=Path)
    p.add_argument('--executor-task-root', type=Path)
    p.add_argument('--unified-resume-from', type=Path)
    p.add_argument('--max-calls', type=int, default=20)
    p.add_argument('--seconds', type=int, default=420)
    p.add_argument('--dump-config', action='store_true')
    return run(p.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
