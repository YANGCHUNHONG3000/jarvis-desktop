"""Explicit, finite OpenMausBot research run; never starts a recurring task."""
import argparse
import json
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.parse import urlsplit

import requests

from agent_service import openmaus_dispatch as dispatch, openmaus_runtime as runtime
from agent_service.openmaus_gateway import DevelopmentGateway

ROOT = Path(__file__).resolve().parent
BASE = ROOT / 'data/assistant_tasks'
STORE = ROOT / 'data/openmaus-isolation/skills'
PACKAGE = ROOT / 'data/openmaus-isolation/v0.1.150/package'


def _port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _emit(**value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def run(job, package, node):
    root = Path(job['root'])
    if (root / 'gateway').exists() or (root / 'dispatch-intent.json').exists():
        raise dispatch.DispatchError('openmaus_previous_attempt_requires_readonly_reconciliation')
    with DevelopmentGateway(root/'gateway', request_marker=job['marker'], request_text=job['prompt'],
                            deadline_seconds=360) as gateway:
        spec = runtime.prepare_runtime(package, root/'runtime',
            gateway_port=urlsplit(gateway.url).port, gateway_token=gateway.token, harness_port=_port())
        stdout, stderr = (root/'stdout.log').open('xb'), (root/'stderr.log').open('xb')
        process = None
        try:
            process = subprocess.Popen(runtime.build_command(spec,node), cwd=spec.home,
                env=runtime.build_environment(spec,node), stdout=stdout, stderr=stderr, shell=False,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            dispatch._new(root/'process.json', {'pid':process.pid,'runtime_root':str(spec.root),
                                               'automatic_tasks':False})
            session=requests.Session();session.trust_env=False
            end=time.monotonic()+35
            healthy=False
            while time.monotonic()<end and process.poll() is None:
                try:
                    response=session.get(f'http://127.0.0.1:{spec.harness_port}/api/health',
                        headers={'Authorization':'Bearer '+spec.control_token},timeout=1)
                    if response.status_code==200:
                        healthy=True;break
                except requests.RequestException:
                    pass
                time.sleep(.25)
            if not healthy:
                raise dispatch.DispatchError('openmaus_runtime_start_failed')
            _emit(state='isolated_runtime_ready')
            with dispatch.McpClient(spec,node,root/'mcp') as client:
                health=client.call('get_system_health',{})
                dispatch._new(root/'health.json',health)
                targets=dispatch.dispatch(job,client,gateway_root=root/'gateway')
                _emit(state='dispatched',task_id=targets['task_id'])
                for _ in range(5):
                    value=dispatch.collect(job,client,timeout=30)
                    _emit(**value)
                    if value['state']=='returned_for_review':
                        return value
                    if value['state'] not in ('running','timed-out','working'):
                        raise dispatch.DispatchError('openmaus_remote_task_not_completed')
                raise dispatch.DispatchError('openmaus_wait_limit_unknown_no_replay')
        finally:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
                dispatch._new(root/'process-stopped.json', {'pid':process.pid,'returncode':process.returncode})
            stdout.close();stderr.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description='Jarvis 隔离研发试接（手动、有限运行）')
    parser.add_argument('--base',type=Path,default=BASE)
    parser.add_argument('--store',type=Path,default=STORE)
    sub=parser.add_subparsers(dest='command',required=True)
    start=sub.add_parser('run');start.add_argument('task_root',type=Path);start.add_argument('job_root',type=Path)
    start.add_argument('--package',type=Path,default=PACKAGE)
    start.add_argument('--node',default=shutil.which('node'))
    retry=sub.add_parser('retry-rejected');retry.add_argument('job_root',type=Path)
    retry.add_argument('--ledger-before',type=Path,required=True)
    retry.add_argument('--package',type=Path,default=PACKAGE)
    retry.add_argument('--node',default=shutil.which('node'))
    for name in ('inspect','admit'):
        p=sub.add_parser(name);p.add_argument('job_root',type=Path)
    hand=sub.add_parser('handoff');hand.add_argument('job_root',type=Path)
    hand.add_argument('--workspace',type=Path,default=ROOT/'data/assistant_workspace')
    hand.add_argument('--expected-id',required=True,help='已保存且关闭的主界面工作区版本；不覆盖新草稿')
    args=parser.parse_args(argv)
    try:
        if args.command=='run':
            job=dispatch.prepare_job(args.task_root,args.base,args.store,args.job_root)
            run(job,args.package,args.node)
        elif args.command=='retry-rejected':
            job=dispatch.prepare_rejected_retry(args.job_root,args.base,args.store,ledger_before=args.ledger_before)
            _emit(state='explicit_rejected_retry_prepared',job_root=job['root'])
            run(job,args.package,args.node)
        elif args.command=='handoff':
            from agent_service.openmaus_handoff import handoff
            result=handoff(args.job_root,args.base,args.store,args.workspace,args.expected_id)
            _emit(**result)
        elif args.command=='admit':
            result=dispatch.admit(args.job_root,args.base,args.store,args.job_root/'gateway')
            _emit(state='candidate_imported_disabled',proposals=[{
                'digest':p['digest'],'id':p['manifest']['id'],'actions':p['actions']}
                for p in result['proposals']])
        else:
            job=dispatch.load_job(args.job_root,args.base,args.store)
            _emit(request=job['request_sha256'],candidate_id=job['candidate_id'],
                  returned=(args.job_root/'returned.json').exists(),
                  admitted=(args.job_root/'admitted.json').exists(),automatic_tasks=False)
        return 0
    except (ValueError,OSError,KeyError,TypeError) as exc:
        # Error codes only; never dump configuration, bearer values or prompts.
        code=str(exc) if isinstance(exc,(dispatch.DispatchError,runtime.OpenMausRuntimeError)) else type(exc).__name__
        _emit(ok=False,error=code)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
