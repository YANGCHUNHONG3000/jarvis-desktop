"""Install the isolated Mem0 worker and a pinned public Chinese ONNX model.

python tools/setup_voice_memory.py --mirror
python tools/setup_voice_memory.py --check  # read-only; no downloads or voice API
"""
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agent_service.voice_paths import data_path
RUNTIME=data_path('voice_memory_runtime')
MODEL_REVISION='46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59'


def verify_model():
    manifest=json.loads((RUNTIME/'model.json').read_text(encoding='utf-8'))
    if (manifest.get('revision')!=MODEL_REVISION or manifest.get('model')!='BAAI/bge-small-zh-v1.5'
            or manifest.get('dimensions')!=512):raise ValueError('memory_model_manifest_invalid')
    path=Path(manifest['path']).resolve();allowed=(RUNTIME/'models').resolve()
    if not path.is_relative_to(allowed):raise ValueError('memory_model_path_invalid')
    for name,info in manifest['files'].items():
        file=(path/name).resolve()
        if not file.is_relative_to(allowed) or sha256(file.read_bytes()).hexdigest()!=info['sha256']:
            raise ValueError('memory_model_changed; preserve the existing cache and inspect it')
    return manifest


def download(mirror):
    endpoint='https://hf-mirror.com' if mirror else 'https://huggingface.co'
    os.environ.update(HF_ENDPOINT=endpoint,HF_HUB_DISABLE_TELEMETRY='1',HF_HUB_DISABLE_XET='1')
    os.environ.pop('HF_HUB_OFFLINE',None)
    import requests
    from huggingface_hub import snapshot_download,configure_http_backend
    def direct():
        session=requests.Session();session.trust_env=False;return session
    configure_http_backend(backend_factory=direct)
    repo='Qdrant/bge-small-zh-v1.5'
    with direct() as session:
        response=session.get(endpoint+'/api/models/'+repo+'/revision/'+MODEL_REVISION,timeout=(5,30));response.raise_for_status()
        metadata=response.json()
    if metadata.get('cardData',{}).get('license')!='mit':raise ValueError('memory_model_license_changed')
    revision=metadata['sha']
    if revision!=MODEL_REVISION:raise ValueError('memory_model_revision_changed')
    path=Path(snapshot_download(repo,revision=revision,cache_dir=str(RUNTIME/'models'),
        allow_patterns=['*.json','model_optimized.onnx','vocab.txt'],token=False,max_workers=2))
    files={str(p.relative_to(path)):dict(sha256=sha256(p.read_bytes()).hexdigest(),size=p.stat().st_size)
        for p in path.rglob('*') if p.is_file()}
    if not {'model_optimized.onnx','tokenizer.json'}<=set(files):raise ValueError('memory_model_incomplete')
    manifest=dict(schema=1,model='BAAI/bge-small-zh-v1.5',repo=repo,revision=revision,license='mit',
        download_endpoint=endpoint,path=str(path),dimensions=512,files=files)
    with (RUNTIME/'model.json').open('x',encoding='utf-8') as stream:json.dump(manifest,stream,indent=2)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true');parser.add_argument('--mirror',action='store_true')
    parser.add_argument('--download-model',action='store_true',help=argparse.SUPPRESS)
    args=parser.parse_args()
    if args.check:
        from agent_service.voice_memory import memory_readiness
        status=memory_readiness()
        if status['ready']:verify_model()
        print(json.dumps(status));return 0 if status['ready'] else 2
    if args.download_model:
        if not (RUNTIME/'model.json').exists():download(args.mirror)
        verify_model();return 0
    executable=RUNTIME/'venv/Scripts/python.exe'
    if not executable.exists():
        subprocess.run([sys.executable,'-m','venv',str(RUNTIME/'venv')],check=True)
    from agent_service.voice_paths import voice_home, isolated
    uv=voice_home()/'runtime/bootstrap/uv.exe'
    install=([str(uv),'pip','install','--python',str(executable)] if isolated() and uv.is_file()
             else [str(executable),'-m','pip','install'])
    subprocess.run([*install,'-r',str(ROOT/'requirements-voice-memory.txt')],check=True)
    command=[str(executable),str(Path(__file__).resolve()),'--download-model']
    if args.mirror:command.append('--mirror')
    subprocess.run(command,check=True)
    print('本地语音记忆已准备好；运行时离线，不自动开麦或调用云API。')
    return 0


if __name__=='__main__':raise SystemExit(main())
