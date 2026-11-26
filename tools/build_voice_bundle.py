"""Build a local Windows voice beta ZIP from Python import closure, never user data."""
import argparse
import ast
from hashlib import sha256
import json
from pathlib import Path
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SEEDS = ['run_jarvis_voice_cloud.py','launch_jarvis_voice_cloud.py',
         'tools/setup_voice_memory.py','tools/setup_voice_turn.py','tools/setup_voice_initiative.py','tools/setup_voice_wake.py',
         'agent_service/voice_onboarding.py','agent_service/voice_memory_backend.py',
         'agent_service/voice_memory_worker.py','agent_service/voice_realtime_window.py']
SEEDS += ['agent_service/voice_device_watch.py']
SEEDS += ['tools/article_reading.py']
ASSETS = ['启动贾维斯语音.cmd','导出诊断日志.cmd','朋友测试说明.txt',
          'installers/Start-JarvisVoice.ps1','installers/Export-JarvisLogs.ps1','installers/voice-bootstrap.json',
          'requirements-voice-realtime.txt','requirements-voice-cloud.txt','requirements-voice-memory.txt','requirements-voice-initiative.txt',
          'personas/jarvis_companion.json','LICENSE','docs/VOICE_INSTALL.md','docs/VOICE_INITIATIVE.md','docs/VOICE_SEARCH_VISION.md',
          'assets/voice_avatar/dragon-portrait.png','assets/voice_avatar/dragon-chibi-atlas.png',
          'assets/voice_avatar/dragon-chibi.ico',
          'assets/voice_avatar/manifest.json','assets/voice_avatar/ASSET_NOTES.md','assets/voice_avatar/prompts.json',
          'docs/VOICE_AVATAR.md','docs/VOICE_MEMORY.md','docs/VOICE_CONTINUITY.md','docs/VOICE_DIAGNOSTICS.md','docs/VOICE_DEVICES.md',
          'docs/ARTICLE_NARRATION.md',
          'assets/voice_wake/model.json','assets/voice_wake/MODEL_CARD.md',
          'agent_service/_vendor/NOTICE','agent_service/_vendor/PIPECAT-LICENSE',
          'agent_service/_vendor/APACHE-LICENSE','agent_service/_vendor/OPEN-LLM-VTUBER-LICENSE',
          'agent_service/_vendor/FUNASR-MODEL-LICENSE','agent_service/_vendor/WORKBUDDY-PET-LICENSE',
          'agent_service/_vendor/SOUNDCARD-LICENSE','agent_service/_vendor/IJSON-LICENSE']


def source_closure():
    result = set()
    pending = [ROOT/p for p in SEEDS]
    def module(parts):
        if not parts or any(not p.isidentifier() for p in parts):
            return
        # Optional legacy sample is external; do not redistribute a local copy.
        if parts == ['tts','protocols_'] or parts == ['protocols_']:
            return
        path = ROOT.joinpath(*parts)
        for candidate in (path.with_suffix('.py'),path/'__init__.py'):
            if candidate.is_file():
                pending.append(candidate)
                for parent in candidate.parents:
                    if parent==ROOT:
                        break
                    init = parent/'__init__.py'
                    if init.is_file():
                        pending.append(init)
                break
    while pending:
        path = pending.pop().resolve()
        relative = path.relative_to(ROOT).as_posix()
        if relative in result:
            continue
        if any(p in {'data','validation','.git','docs'} for p in path.relative_to(ROOT).parts):
            raise ValueError('voice_bundle_forbidden_source')
        result.add(relative)
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        package = list(path.parent.relative_to(ROOT).parts)
        for node in ast.walk(tree):
            if isinstance(node,ast.Import):
                for alias in node.names:
                    module(alias.name.split('.'))
            elif isinstance(node,ast.ImportFrom):
                base = package[:len(package)-node.level+1] if node.level else []
                base += node.module.split('.') if node.module else []
                module(base)
                for alias in node.names:
                    module(base+[alias.name])
    return result


def build(output):
    output = Path(output).resolve()
    files = sorted(source_closure() | set(ASSETS))
    manifest = {'schema':1,'product':'Jarvis voice Windows x64 BYOK beta','files':{}}
    contents = {}
    for name in files:
        data = (ROOT/name).read_bytes()
        if re.search(rb'sk-[A-Za-z0-9_-]{24,}',data):
            raise ValueError('voice_bundle_possible_secret')
        contents[name] = data
        manifest['files'][name] = {'sha256':sha256(data).hexdigest(),'size':len(data)}
    output.parent.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(output,'x',compression=zipfile.ZIP_DEFLATED) as bundle:
        for name,data in contents.items():
            bundle.writestr('JarvisVoice/'+name,data)
        bundle.writestr('JarvisVoice/bundle-manifest.json',json.dumps(manifest,ensure_ascii=False,indent=2))
    return {'path':str(output),'files':len(files),'sha256':sha256(output.read_bytes()).hexdigest()}


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output')
    print(json.dumps(build(parser.parse_args().output),ensure_ascii=False))
