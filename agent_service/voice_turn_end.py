"""Offline Pipecat Smart Turn adapter and nonblocking Queue/Event endpoint gate."""
from collections import deque
from dataclasses import dataclass,field
from hashlib import sha256
import json,math
from pathlib import Path
import queue,threading,time

ROOT=Path(__file__).resolve().parents[1]
MODEL_FILE='smart-turn-v3.2-cpu.onnx'
MODEL_REVISION='f766f81d3cfdf7737ac64aad813d91bbfd56bf93'
MODEL_SHA256='2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f'
MODEL_SIZE=8679182
from .voice_paths import data_path
MODEL_DIRECTORY=data_path('voice_turn_runtime')


def turn_readiness():
    return dict(ready=(MODEL_DIRECTORY/MODEL_FILE).is_file() and (MODEL_DIRECTORY/'model.json').is_file(),backend='pipecat-smart-turn-v3.2',
        network='offline',minimum_silence_ms=1200,maximum_silence_ms=3000,
        uncertain_silence_ms=1500,fast_probability=.9,
        integrity='verified_during_preparation')


def verify_model(directory=MODEL_DIRECTORY):
    directory=Path(directory)
    if not (directory/'model.json').is_file() or not (directory/MODEL_FILE).is_file():
        raise ValueError('voice_turn_model_missing; run python tools/setup_voice_turn.py')
    manifest=json.loads((directory/'model.json').read_text(encoding='utf-8'))
    path=directory/MODEL_FILE
    if (manifest.get('revision')!=MODEL_REVISION or manifest.get('sha256')!=MODEL_SHA256
            or path.stat().st_size!=MODEL_SIZE or sha256(path.read_bytes()).hexdigest()!=MODEL_SHA256):
        raise ValueError('voice_turn_model_changed')
    return path


class SmartTurnModel:
    def __init__(self,directory=MODEL_DIRECTORY):
        import numpy as np
        import onnxruntime as ort
        from ._vendor.smart_turn_features import compute_whisper_log_mel_features
        path=verify_model(directory)
        ort.disable_telemetry_events()
        options=ort.SessionOptions();options.execution_mode=ort.ExecutionMode.ORT_SEQUENTIAL
        options.inter_op_num_threads=1;options.intra_op_num_threads=2
        self.session=ort.InferenceSession(str(path),sess_options=options,providers=['CPUExecutionProvider'])
        self.options=ort.RunOptions();self.np=np;self.features=compute_whisper_log_mel_features

    def predict(self,pcm):
        started=time.perf_counter();np=self.np
        if not pcm or len(pcm)%2:raise ValueError('voice_turn_pcm_invalid')
        audio=np.frombuffer(pcm,dtype='<i2')[-128000:].astype(np.float32)/32768.0
        audio=np.pad(audio,(128000-len(audio),0))
        features=self.features(audio,do_normalize=True)[None]
        probability=float(self.session.run(None,{'input_features':features},self.options)[0][0].item())
        if not math.isfinite(probability) or not 0<=probability<=1:raise ValueError('voice_turn_probability_invalid')
        return dict(probability=probability,elapsed_ms=round((time.perf_counter()-started)*1000,2))

    def cancel(self):self.options.terminate=True


@dataclass
class Prediction:
    key:tuple
    pcm:bytes
    done:threading.Event=field(default_factory=threading.Event)
    result:dict|None=None
    error:str|None=None


class TurnEndGate:
    # Retained Chinese question+modifier WAVs split at 900 ms. A 300 ms grace
    # keeps these continuations together; semantic prediction and 3 s fallback
    # remain upstream Smart Turn, and early playback interruption is independent.
    minimum_silence_ms=1200
    uncertain_silence_ms=1500
    fast_probability=.9
    maximum_silence_ms=3000

    def __init__(self,model_factory=SmartTurnModel):
        self.model_factory=model_factory;self.model=None;self.thread=None
        self.queue=queue.Queue(maxsize=1);self.stop_event=threading.Event();self.lock=threading.RLock()
        self.current=None;self.error=None;self.closed=False
        self.events=deque(maxlen=200);self.predictions=0;self.discarded=0;self.endings=0

    @property
    def running(self):return self.thread is not None and self.thread.is_alive() and not self.stop_event.is_set()

    def prepare(self):
        if self.closed:raise ValueError('voice_turn_gate_closed')
        if self.running:return
        self.model=self.model_factory()
        self.model.predict(b'\0\0'*16000)  # local warmup; never opens a device/network
        self.thread=threading.Thread(target=self._run,name='SmartTurnEndpoint',daemon=True);self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            try:request=self.queue.get(timeout=.1)
            except queue.Empty:continue
            try:
                request.result=self.model.predict(request.pcm)
                with self.lock:
                    self.predictions+=1
                    self.events.append(dict(kind='prediction',key=request.key,**request.result))
            except Exception as error:
                request.error=type(error).__name__+':'+str(error)
                if not self.stop_event.is_set():self.error=request.error
            finally:request.done.set()

    def reset(self):
        with self.lock:
            if self.current is not None:self.discarded+=1
            self.current=None

    def should_end(self,frames,last_voice,now):
        """Called only at a quiet boundary; stale results cannot commit a turn."""
        frames=tuple(frames)
        if not frames:return False
        silence=(now-last_voice)*1000
        with self.lock:
            if self.closed or self.error:raise ValueError('voice_turn_gate_failed:'+str(self.error))
            if not self.running:raise ValueError('voice_turn_worker_stopped')
            if silence<self.minimum_silence_ms:return False
            key=(frames[0].sequence,last_voice)
            if self.current is not None and self.current.key!=key:
                self.discarded+=1;self.current=None
            if self.current is None:
                request=Prediction(key,b''.join(f.pcm for f in frames[-267:])[-256000:])
                try:self.queue.put_nowait(request)
                except queue.Full:
                    if silence>=self.maximum_silence_ms:raise ValueError('voice_turn_worker_unresponsive')
                    return False
                self.current=request
            request=self.current
            if request.done.is_set() and request.error:raise ValueError('voice_turn_inference_failed:'+request.error)
            probability=request.result['probability'] if request.done.is_set() else None
            # Keep upstream's 0.5 complete/incomplete boundary. Only a confident
            # complete result gets the shortest wait; ambiguous prosody gets grace.
            complete=(probability is not None and probability>.5 and silence>=(
                self.minimum_silence_ms if probability>=self.fast_probability else self.uncertain_silence_ms))
            timeout=silence>=self.maximum_silence_ms
            if complete or timeout:
                self.endings+=1
                self.events.append(dict(kind='end',key=key,silence_ms=round(silence,1),
                    reason='model_complete' if complete else 'maximum_silence',
                    probability=request.result['probability'] if request.done.is_set() else None))
                self.current=None;return True
            return False

    def close(self):
        with self.lock:
            if self.closed:return
            self.closed=True;self.stop_event.set()
            if self.model is not None:self.model.cancel()
        if self.thread is not None:
            self.thread.join(2)
            if self.thread.is_alive():raise ValueError('voice_turn_worker_not_stopped')

    def diagnostics(self):
        with self.lock:
            return dict(backend='pipecat-smart-turn-v3.2',running=self.running,error=self.error,
                minimum_silence_ms=self.minimum_silence_ms,maximum_silence_ms=self.maximum_silence_ms,
                uncertain_silence_ms=self.uncertain_silence_ms,fast_probability=self.fast_probability,
                predictions=self.predictions,discarded=self.discarded,endings=self.endings,events=list(self.events))
