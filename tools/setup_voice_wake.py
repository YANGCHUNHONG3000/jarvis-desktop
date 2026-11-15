"""Prepare the pinned Apache-2.0 Chinese keyword model; no microphone/API/keys."""
import argparse,json,sys,uuid
from pathlib import Path
from hashlib import sha256
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from agent_service.voice_wake import MODEL_DIR,SPEC_FILE,KEYWORDS,verify_model


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true');parser.add_argument('--mirror',action='store_true')
    args=parser.parse_args()
    if args.check:
        try:verify_model()
        except (ValueError,OSError):print('Chinese wake model not ready');return 2
        print('Chinese wake model ready');return 0
    import requests
    spec=json.loads(SPEC_FILE.read_text(encoding='utf-8'));MODEL_DIR.mkdir(parents=True,exist_ok=True)
    session=requests.Session();session.trust_env=False
    try:
        for name,row in spec['files'].items():
            target=MODEL_DIR/name
            if target.exists():
                if target.stat().st_size!=row['size'] or sha256(target.read_bytes()).hexdigest()!=row['sha256']:
                    raise ValueError('voice_wake_existing_model_changed; file preserved')
                continue
            partial=MODEL_DIR/(name+'.'+uuid.uuid4().hex+'.partial')
            if name=='keywords.txt':partial.write_bytes(KEYWORDS.encode('utf-8'))
            else:
                with session.get(row['url'],stream=True,timeout=(5,15)) as response:
                    response.raise_for_status()
                    with partial.open('xb') as out:
                        total=0
                        for chunk in response.iter_content(65536):
                            total+=len(chunk)
                            if total>row['size']:raise ValueError('voice_wake_download_too_large')
                            out.write(chunk)
            if partial.stat().st_size!=row['size'] or sha256(partial.read_bytes()).hexdigest()!=row['sha256']:
                raise ValueError('voice_wake_download_mismatch; partial preserved')
            partial.rename(target)
    finally:session.close()
    verify_model();print('中文本地唤醒模型已就绪，准备过程未开麦/调用付费API。');return 0


if __name__=='__main__':raise SystemExit(main())
