"""Private offline SenseVoice/librosa worker. Never opens a device or cloud API."""
import base64,contextlib,importlib.metadata,json,os
from hashlib import sha256
from pathlib import Path
import re,socket,sys,time,traceback
ROOT=Path(__file__).resolve().parents[1]
RUNTIME=ROOT/'data/voice_affect_runtime'
os.environ.update(HF_HUB_OFFLINE='1',MODELSCOPE_OFFLINE='1',TRANSFORMERS_OFFLINE='1',
    NUMBA_CACHE_DIR=str(RUNTIME/'numba'),HF_HUB_DISABLE_TELEMETRY='1')
network_attempts=[]
def no_network(*args,**kwargs):network_attempts.append(True);raise RuntimeError('voice_affect_network_forbidden')
socket.socket.connect=no_network;socket.socket.connect_ex=no_network;socket.create_connection=no_network


class AcousticModel:
    def __init__(self):
        import numpy as np,torch
        torch.set_num_threads(2);torch.set_num_interop_threads(1)
        manifest=json.loads((RUNTIME/'model.json').read_text(encoding='utf-8'));path=Path(manifest['path'])
        if manifest.get('model')!='SenseVoiceSmall':raise ValueError('voice_affect_model_invalid')
        for package,version in manifest['versions'].items():
            if importlib.metadata.version(package)!=version:raise ValueError('voice_affect_dependency_changed:'+package)
        for name,info in manifest['files'].items():
            if sha256((path/name).read_bytes()).hexdigest()!=info['sha256']:raise ValueError('voice_affect_model_changed')
        source=Path(importlib.metadata.distribution('funasr').locate_file('funasr/models/sense_voice/model.py'))
        if sha256(source.read_bytes()).hexdigest()!=manifest['source_sha256']:raise ValueError('voice_affect_source_changed')
        from funasr import AutoModel
        self.model=AutoModel(model=str(path),device='cpu',ncpu=2,disable_update=True,
            trust_remote_code=False,disable_pbar=True,disable_log=True)
        import librosa
        self.np=np;self.librosa=librosa
        # Warm community inference/JIT before admission, using synthetic silence/tone.
        self.model.generate(input=np.zeros(16000,dtype=np.float32),cache={},language='zh',use_itn=False,disable_pbar=True)
        self.pitch(np.sin(2*np.pi*150*np.arange(16000)/16000).astype(np.float32)*.05)

    def pitch(self,audio):
        return self.librosa.pyin(audio,fmin=60,fmax=500,sr=16000,frame_length=1024,hop_length=512,n_thresholds=20)

    def analyze(self,pcm):
        started=time.perf_counter();np=self.np
        if not isinstance(pcm,bytes) or len(pcm)%2 or not 0<len(pcm)<=960000:raise ValueError('voice_affect_pcm_invalid')
        full=np.frombuffer(pcm,dtype='<i2');audio=full[-128000:].astype(np.float32)/32768.0
        rms=float(np.sqrt(np.mean(audio**2)))
        quality=dict(rms_dbfs=round(20*np.log10(max(rms,1e-8)),2),clipping_fraction=float(np.mean(np.abs(audio)>=.999)))
        common=dict(source='SenseVoiceSmall+librosa',total_audio_seconds=len(full)/16000,
            observed_audio_seconds=len(audio)/16000,ser_confidence=None,confidence_kind='uncalibrated_discrete_tag',quality=quality)
        if len(audio)<6400 or rms<.001 or quality['clipping_fraction']>.05:
            return dict(status='insufficient_audio',emotion_hint='unknown',**common,elapsed_ms=round((time.perf_counter()-started)*1000,2))
        result=self.model.generate(input=audio,cache={},language='zh',use_itn=False,disable_pbar=True)
        tags=re.findall(r'<\|([^|]+)\|>',result[0]['text'])
        mapping={'NEUTRAL':'neutral','HAPPY':'happy','SAD':'sad','ANGRY':'angry','EMO_UNKNOWN':'unknown'}
        hint=next((mapping[t] for t in tags if t in mapping),'unknown')
        recent=audio[-48000:];f0,voiced,probability=self.pitch(recent)
        finite=f0[np.isfinite(f0)];median=float(np.median(finite)) if len(finite) else None
        recent_frames=self.librosa.feature.rms(y=audio,frame_length=512,hop_length=320)[0]
        active=float(np.sum(recent_frames>.003)*.02)
        prosody=dict(pitch_observed_seconds=len(recent)/16000,pitch_median_hz=round(median,2) if median else None,
            pitch_p10_hz=round(float(np.percentile(finite,10)),2) if len(finite) else None,
            pitch_p90_hz=round(float(np.percentile(finite,90)),2) if len(finite) else None,
            voiced_fraction=round(float(np.mean(voiced)),3),active_seconds=round(min(active,len(audio)/16000),3),
            low_energy_fraction=round(float(np.mean(recent_frames<=.003)),3))
        return dict(status='observed',emotion_hint=hint,tags=[t for t in tags if t in mapping or t in ('Speech','Laughter','Crying')],
            **common,prosody=prosody,elapsed_ms=round((time.perf_counter()-started)*1000,2))


def main():
    sys.stdin.reconfigure(encoding='utf-8');sys.stdout.reconfigure(encoding='utf-8');output=sys.stdout
    model=None;failure=None
    try:
        with contextlib.redirect_stdout(sys.stderr):model=AcousticModel()
    except Exception as error:failure=type(error).__name__+':'+str(error);traceback.print_exc(file=sys.stderr)
    for line in sys.stdin:
        request=json.loads(line);operation=request.get('op')
        try:
            if operation=='close':value={'closed':True}
            elif failure is not None:raise ValueError(failure)
            elif operation=='ready':value={'ready':True,'model':'SenseVoiceSmall','network':'offline'}
            elif operation=='analyze':
                with contextlib.redirect_stdout(sys.stderr):value=model.analyze(base64.b64decode(request['pcm'],validate=True))
            else:raise ValueError('voice_affect_operation_invalid')
            response=dict(id=request['id'],ok=True,result=value,network_attempts=len(network_attempts))
        except Exception as error:
            response=dict(id=request['id'],ok=False,error=type(error).__name__+':'+str(error),network_attempts=len(network_attempts))
        output.write(json.dumps(response,ensure_ascii=False,allow_nan=False)+'\n');output.flush()
        if operation=='close':break


if __name__=='__main__':main()
