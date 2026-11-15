"""Explicit public Smart Turn model setup; never installs the Pipecat framework."""
import argparse,importlib.util,json
from hashlib import sha256
from pathlib import Path
import sys,uuid
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from agent_service.voice_turn_end import (MODEL_DIRECTORY,MODEL_FILE,MODEL_REVISION,MODEL_SHA256,
    MODEL_SIZE,turn_readiness,verify_model)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true');parser.add_argument('--mirror',action='store_true')
    args=parser.parse_args();manifest=MODEL_DIRECTORY/'model.json'
    if args.check:
        status=turn_readiness()
        if status['ready']:verify_model()
        print(json.dumps(status));return 0 if status['ready'] else 2
    if (MODEL_DIRECTORY/MODEL_FILE).exists() or manifest.exists():
        verify_model();print('Smart Turn本地模型已就绪。');return 0
    for dependency in ('numpy','onnxruntime'):
        if importlib.util.find_spec(dependency) is None:raise ValueError('Existing voice dependency missing: '+dependency)
    import requests
    endpoint='https://hf-mirror.com' if args.mirror else 'https://huggingface.co'
    MODEL_DIRECTORY.mkdir(parents=True,exist_ok=True)
    partial=MODEL_DIRECTORY/(MODEL_FILE+'.'+uuid.uuid4().hex+'.partial')
    session=requests.Session();session.trust_env=False
    try:
        with session.get(endpoint+'/pipecat-ai/smart-turn-v3/resolve/'+MODEL_REVISION+'/'+MODEL_FILE,
                stream=True,timeout=(5,30)) as response:
            response.raise_for_status()
            with partial.open('xb') as stream:
                for chunk in response.iter_content(65536):stream.write(chunk)
        if partial.stat().st_size!=MODEL_SIZE or sha256(partial.read_bytes()).hexdigest()!=MODEL_SHA256:
            raise ValueError('voice_turn_download_mismatch; partial preserved')
        partial.rename(MODEL_DIRECTORY/MODEL_FILE)
        with manifest.open('x',encoding='utf-8') as stream:
            json.dump(dict(schema=1,repo='pipecat-ai/smart-turn-v3',revision=MODEL_REVISION,
                file=MODEL_FILE,sha256=MODEL_SHA256,size=MODEL_SIZE,license='bsd-2-clause',download_endpoint=endpoint),stream,indent=2)
    finally:session.close()
    verify_model();print('Smart Turn本地模型已就绪，运行期离线，不自动开麦或调用云API。');return 0


if __name__=='__main__':raise SystemExit(main())
