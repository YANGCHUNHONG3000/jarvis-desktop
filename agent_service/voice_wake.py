"""Chinese offline keyword admission over the existing companion, no new recorder.

Sherpa-onnx Apache-2.0 KeywordSpotter API; model bytes are pinned separately.
The gate is an upper-layer input permission, never a second Runtime controller.
"""
from hashlib import sha256
import json
import queue
from pathlib import Path
import threading
import time

from .voice_avatar import AvatarSettings
from .voice_paths import ROOT,data_path
from .voice_realtime import RealtimeConversation

MODEL_DIR=data_path('voice_wake/model')
SPEC_FILE=ROOT/'assets/voice_wake/model.json'
KEYWORDS='j iǎ w éi s ī :1.5 #0.35 @贾维斯\nh uí d ào d ài j ī :1.5 #0.35 @回到待机\n'


class WakeSettings(AvatarSettings):
    def __init__(self,path=None):self.path=Path(path) if path is not None else data_path('voice-wake.json')
    def read(self):
        # Old profiles keep their previous no-auto-mic behavior until enabled.
        value=dict(schema=1,enabled=False)
        if self.path.exists():value.update(json.loads(self.path.read_text(encoding='utf-8')))
        if value['schema']!=1 or type(value['enabled']) is not bool:raise ValueError('voice_wake_settings_invalid')
        return value


def verify_model(folder=None):
    folder=Path(folder) if folder is not None else data_path('voice_wake/model')
    spec=json.loads(SPEC_FILE.read_text(encoding='utf-8'))
    for name,row in spec['files'].items():
        p=Path(folder)/name
        if not p.is_file() or p.stat().st_size!=row['size'] or sha256(p.read_bytes()).hexdigest()!=row['sha256']:
            raise ValueError('voice_wake_model_missing_or_changed')
    return spec


def wake_readiness():
    enabled=WakeSettings().read()['enabled']
    result=dict(enabled=enabled,ready=not enabled,provider='sherpa-onnx',local_only=True)
    if enabled:
        try:
            import importlib.metadata
            spec=verify_model()
            if importlib.metadata.version('sherpa-onnx')!=spec['engine_version']:raise ValueError('voice_wake_engine_version_mismatch')
            result['ready']=True
        except (ValueError,OSError,ImportError,importlib.metadata.PackageNotFoundError) as exc:
            result['error']=str(exc) if isinstance(exc,ValueError) else 'voice_wake_model_or_engine_missing'
    return result


class ChineseKeywordSpotter:
    def __init__(self,folder=None):
        import sherpa_onnx
        folder=Path(folder) if folder is not None else data_path('voice_wake/model')
        spec=verify_model(folder);folder=Path(folder)
        if sherpa_onnx.__version__!=spec['engine_version']:raise ValueError('voice_wake_engine_version_mismatch')
        self.model=sherpa_onnx.KeywordSpotter(tokens=str(folder/'tokens.txt'),
            encoder=str(folder/spec['encoder']),decoder=str(folder/spec['decoder']),joiner=str(folder/spec['joiner']),
            keywords_file=str(folder/'keywords.txt'),num_threads=2,provider='cpu',keywords_threshold=.35)
        self.calls=0;self.elapsed=0

    def detect(self,pcm,sample_rate=16000):
        import numpy as np
        if type(pcm) is not bytes or not pcm or len(pcm)%2 or sample_rate!=16000:
            raise ValueError('voice_wake_pcm_invalid')
        start=time.monotonic();stream=self.model.create_stream()
        stream.accept_waveform(16000,np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768)
        stream.accept_waveform(16000,np.zeros(10560,dtype=np.float32));stream.input_finished()
        detected=set()
        while self.model.is_ready(stream):
            self.model.decode_stream(stream);keyword=self.model.get_result(stream)
            if keyword:detected.add(keyword);self.model.reset_stream(stream)
        self.calls+=1;self.elapsed+=time.monotonic()-start
        return detected


class WakeConversation(RealtimeConversation):
    def __init__(self,*args,wake_detector,**kwargs):
        self.wake_detector=wake_detector;self.awake=False;self.rejected_before_wake=0
        self.wake_events=[];self.wake_revision=0;self.input_boundary=0;self.rejected_stale=0
        super().__init__(*args,**kwargs)

    def set_awake(self,value,reason):
        with self.lock:
            self.wake_revision+=1
            if self.awake!=value:
                self.awake=value;self.wake_events.append(dict(awake=value,reason=reason,at=time.monotonic()))
        self.notify()

    def standby(self,reason='local_sleep_command'):
        with self.lock:
            self.set_awake(False,reason)
            self.input_boundary=time.monotonic()
            self.pending.clear() # Only unsent local inputs; never erase a paid turn or receipt.
            while True:
                try:self.runtime.input_queue.get_nowait()
                except queue.Empty:break
            self.interrupt(reason)
            if self.initiative is not None:self.initiative.hush()

    def accept(self,segment):
        from .voice_capabilities import ManualQuestion
        if self.stop_event.is_set():return
        if isinstance(segment,ManualQuestion):
            with self.lock:
                self.set_awake(True,'explicit_manual_question');super().accept(segment)
            return
        else:
            with self.lock:
                revision=self.wake_revision
                if segment.end_time<=self.input_boundary:self.rejected_stale+=1;return
            words=self.wake_detector.detect(segment.pcm,segment.sample_rate)
            with self.lock:
                if self.stop_event.is_set() or revision!=self.wake_revision:self.rejected_stale+=1;return
                if '回到待机' in words:
                    self.standby();return
                if not self.awake and '贾维斯' in words:self.set_awake(True,'local_chinese_keyword')
                if not self.awake:
                    self.rejected_before_wake+=1;self.notify();return
                super().accept(segment)

    def begin(self,segment,initiative_ready=None):
        with self.lock:
            if initiative_ready is not None:
                previous=self.active
                super().begin(segment,initiative_ready)
                if self.active is not None and self.active is not previous:
                    self.set_awake(True,'authorized_assistant_contact')
                return
            if self.awake:super().begin(segment)

    def finish(self,job):
        super().finish(job)
        if job.row.get('quiet_requested'):self.standby('user_requested_quiet')

    def snapshot(self):
        state=super().snapshot()
        state['wake']=dict(enabled=True,awake=self.awake,wake_phrase='贾维斯',sleep_phrase='回到待机',
            rejected_segments=self.rejected_before_wake,events=list(self.wake_events),
            local_detector_calls=self.wake_detector.calls,local_detector_seconds=self.wake_detector.elapsed,
            permission_revision=self.wake_revision,rejected_stale_segments=self.rejected_stale,
            background_audio_saved=False,standby_audio_uploaded=False)
        return state
