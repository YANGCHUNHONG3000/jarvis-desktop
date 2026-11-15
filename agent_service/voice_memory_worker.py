"""Isolated offline Mem0 worker. This module is not imported by the voice UI."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import socket
import sys
import traceback

os.environ.update(MEM0_TELEMETRY='false',HF_HUB_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',TRANSFORMERS_OFFLINE='1')
network_attempts=[]
def forbid_network(*args,**kwargs):
    network_attempts.append('blocked');raise RuntimeError('memory_worker_network_forbidden')
socket.socket.connect=forbid_network
socket.create_connection=forbid_network


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--directory',required=True)
    parser.add_argument('--import-legacy',action='store_true');args=parser.parse_args()
    sys.stdin.reconfigure(encoding='utf-8');sys.stdout.reconfigure(encoding='utf-8')
    os.environ['MEM0_DIR']=str(Path(args.directory)/'mem0-config')
    output=sys.stdout;backend=None
    try:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                from .voice_memory_backend import LocalVoiceMemory
                backend=LocalVoiceMemory(args.directory,import_legacy=args.import_legacy)
        except Exception as error:
            traceback.print_exc(file=sys.stderr)
            first=json.loads(sys.stdin.readline())
            output.write(json.dumps(dict(id=first.get('id'),ok=False,error=type(error).__name__+':'+str(error),
                network_attempts=len(network_attempts)),ensure_ascii=False)+'\n');output.flush()
            return
        for line in sys.stdin:
            request=json.loads(line);identifier=request.get('id');operation=request.get('op')
            try:
                if operation not in {'restore','begin','begin_proactive','reply','terminal','recall','status','close','browse','manage','export'}:
                    raise ValueError('memory_operation_not_allowed')
                with contextlib.redirect_stdout(sys.stderr):
                    value=getattr(backend,operation)(**request.get('args',{}))
                response=dict(id=identifier,ok=True,result=value,network_attempts=len(network_attempts))
            except Exception as error:
                traceback.print_exc(file=sys.stderr)
                response=dict(id=identifier,ok=False,error=type(error).__name__+':'+str(error),network_attempts=len(network_attempts))
            output.write(json.dumps(response,ensure_ascii=False)+'\n');output.flush()
            if operation=='close':backend=None;break
    finally:
        if backend is not None:backend.close()


if __name__=='__main__':main()
