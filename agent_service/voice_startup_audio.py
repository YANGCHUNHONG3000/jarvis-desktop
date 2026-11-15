"""A local startup greeting cache using the existing authorized Doubao and player."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path

from .voice_avatar import AvatarSettings
from .voice_paths import data_path

DEFAULT_GREETING='你好，我在'
VOICE_CONTROL={'speech_rate':-4,'context_text':'用自然、温暖、沉稳的语气，像可靠的老朋友，轻声打招呼，不夸张，不播音腔。'}


class StartupSettings(AvatarSettings):
    def __init__(self,path=None):
        self.path=Path(path) if path is not None else data_path('voice-startup.json')

    def read(self):
        value=dict(schema=1,enabled=True,greeting_enabled=True,greeting=DEFAULT_GREETING)
        if self.path.exists():value.update(json.loads(self.path.read_text(encoding='utf-8')))
        if (value['schema']!=1 or type(value['enabled']) is not bool
                or type(value['greeting_enabled']) is not bool
                or type(value['greeting']) is not str or not value['greeting'].strip()):
            raise ValueError('voice_startup_settings_invalid')
        return value


def greeting_identity(text):
    from .voice_cloud import SPEAKER,TTS_URL
    content=dict(schema=1,text=text.strip(),speaker=SPEAKER,endpoint=TTS_URL,
        sample_rate=24000,channels=1,sample_width=2,voice_control=VOICE_CONTROL)
    return sha256(json.dumps(content,ensure_ascii=False,sort_keys=True).encode()).hexdigest(),content


def cached_greeting(text,stop,*,cache_dir=None,voice_factory=None):
    """An exclusive durable claim prevents a failed/unknown generation being paid twice."""
    from .voice_cloud import DoubaoVoice,read_permission,pending_voice_reservations
    read_permission()
    key,identity=greeting_identity(text)
    folder=(Path(cache_dir) if cache_dir is not None else data_path('voice_startup/cache'))/key
    manifest=folder/'complete.json';audio=folder/'audio.pcm'
    if manifest.exists():
        receipt=json.loads(manifest.read_text(encoding='utf-8'))
        raw=audio.read_bytes()
        if (receipt['identity']!=identity or not raw or len(raw)%2
                or len(raw)!=receipt['pcm_bytes'] or sha256(raw).hexdigest()!=receipt['pcm_sha256']
                or receipt['tts_call'].get('state')!='settled'):
            raise ValueError('voice_startup_cache_changed')
        return audio,receipt,True
    if stop():raise ValueError('voice_startup_cancelled')
    if pending_voice_reservations():raise ValueError('voice_prior_effect_unknown')
    folder.mkdir(parents=True,exist_ok=True)
    try:claim=os.open(folder/'claim.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:raise ValueError('voice_startup_prior_generation_unfinished') from None
    with os.fdopen(claim,'w',encoding='utf-8') as out:json.dump(identity,out,ensure_ascii=False)
    voice=(voice_factory or DoubaoVoice)()
    # Finish the accounting for an already dispatched greeting even when its
    # presentation was skipped. Do not abort a paid stream merely to close UI.
    voice.stop=lambda:stop() and voice.last_tts is None
    digest=sha256();total=0
    try:
        with (folder/'audio.part').open('xb') as out:
            for chunk in voice.synthesize(text.strip(),voice_control=deepcopy(VOICE_CONTROL)):
                out.write(chunk);digest.update(chunk);total+=len(chunk)
        if not total or total%2 or not voice.last_tts or voice.last_tts.get('state')!='settled':
            raise ValueError('voice_startup_no_complete_audio')
        (folder/'audio.part').replace(audio)
        receipt=dict(identity=identity,pcm_bytes=total,pcm_sha256=digest.hexdigest(),
            tts_call=deepcopy(voice.last_tts))
        if hasattr(voice,'tts_ledger'):receipt['generation_ledger']=str(voice.tts_ledger.path)
        temp=folder/'complete.tmp';temp.write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
        temp.replace(manifest)
        return audio,receipt,False
    finally:voice.close()


def play_greeting(text,device,stop,*,cache_dir=None):
    from .voice_companion import play_pcm
    audio,receipt,hit=cached_greeting(text,stop,cache_dir=cache_dir)
    if stop():return dict(state='skipped',cache_hit=hit,cache=receipt)
    def chunks():
        with audio.open('rb') as source:
            while block:=source.read(4800):yield block
    playback=play_pcm(chunks(),device,stop)
    return dict(state='completed',cache_hit=hit,cache=receipt,playback=playback)
