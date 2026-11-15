"""Register and hash an existing local SenseVoiceSmall cache; never downloads."""
import argparse,importlib.metadata,json
from hashlib import sha256
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1];RUNTIME=ROOT/'data/voice_affect_runtime'
FILES=['model.pt','config.yaml','configuration.json','am.mvn','tokens.json','chn_jpn_yue_eng_ko_spectok.bpe.model']


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--check',action='store_true')
    parser.add_argument('--model-dir');args=parser.parse_args()
    if args.check:
        manifest=RUNTIME/'model.json';print(json.dumps(dict(ready=manifest.is_file(),network='offline',downloads=0)))
        return 0 if manifest.is_file() else 2
    model=Path(args.model_dir) if args.model_dir else Path.home()/'.cache/modelscope/models/iic--SenseVoiceSmall/snapshots/master'
    model=model.resolve()
    if not all((model/f).is_file() for f in FILES):raise ValueError('Existing SenseVoiceSmall files missing; use --model-dir')
    files={f:dict(sha256=sha256((model/f).read_bytes()).hexdigest(),size=(model/f).stat().st_size) for f in FILES}
    versions={p:importlib.metadata.version(p) for p in ['funasr','librosa','torch','numpy']}
    source=Path(importlib.metadata.distribution('funasr').locate_file('funasr/models/sense_voice/model.py'))
    record=dict(schema=1,model='SenseVoiceSmall',path=str(model),files=files,versions=versions,
        source_sha256=sha256(source.read_bytes()).hexdigest(),license='FunASR Model Open Source License 1.1',
        model_source='https://huggingface.co/FunAudioLLM/SenseVoiceSmall',
        license_source='https://github.com/modelscope/FunASR/blob/main/MODEL_LICENSE')
    RUNTIME.mkdir(parents=True,exist_ok=True);manifest=RUNTIME/'model.json'
    if manifest.exists():
        if json.loads(manifest.read_text(encoding='utf-8'))!=record:raise ValueError('Existing affect model manifest changed; preserve and inspect')
    else:
        with manifest.open('x',encoding='utf-8') as stream:json.dump(record,stream,indent=2)
    print(json.dumps(dict(ready=True,model=record['model'],network='offline',downloads=0,versions=versions)))
    return 0


if __name__=='__main__':raise SystemExit(main())
