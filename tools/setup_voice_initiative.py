"""Prepare only the optional, isolated initiative timer dependencies."""
import argparse
from hashlib import sha256
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from agent_service.voice_paths import data_path,voice_home


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true')
    parser.add_argument('--mirror',action='store_true',help=argparse.SUPPRESS)
    args=parser.parse_args()
    folder=data_path('voice_initiative_runtime');target=folder/'site-packages'
    requirements=ROOT/'requirements-voice-initiative.txt'
    expected=sha256(requirements.read_bytes()).hexdigest()
    marker=folder/'installed.json'
    try:
        versions={d.metadata['Name'].lower():d.version for d in importlib.metadata.distributions(path=[str(target)])}
        good=(json.loads(marker.read_text())['requirements_sha256']==expected
            and versions.get('apscheduler')=='3.11.3' and versions.get('tzlocal')=='5.3.1')
    except (OSError,ValueError,KeyError):good=False
    if good or args.check:
        print(json.dumps(dict(ready=good,paid_calls=0,microphone_opened=False)))
        return 0 if good else 2
    folder.mkdir(parents=True,exist_ok=True)
    uv=voice_home()/'runtime/bootstrap/uv.exe'
    command=([str(uv),'pip','install','--python',sys.executable,'--target',str(target)] if uv.is_file()
             else [sys.executable,'-m','pip','install','--target',str(target),'--upgrade'])
    subprocess.run([*command,'-r',str(requirements)],check=True)
    marker.write_text(json.dumps(dict(schema=1,requirements_sha256=expected,
        licenses='APScheduler MIT; dependencies retain their distribution licenses')),encoding='utf-8')
    print('主动陪伴单次调度依赖已准备；未开麦、未调用付费API、未启用Windows定时任务。')
    return 0


if __name__=='__main__':raise SystemExit(main())
