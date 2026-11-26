"""Local, metadata-only voice diagnostics. No model/audio imports or uploads."""
import argparse
import atexit
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from logging.handlers import QueueHandler, QueueListener
import math
import os
from pathlib import Path
import platform
import queue
import re
import sys
import threading
import time
import uuid
import zipfile

from .voice_paths import ROOT, voice_home

BUILD_LABEL='friends-beta-20261114'
BUILD_FILES=['run_jarvis_voice_cloud.py','agent_service/voice_diagnostics.py','agent_service/voice_realtime.py',
             'agent_service/voice_realtime_window.py','requirements-voice-realtime.txt']
_session=None
_install_failed=False
STATES={'preparing','ready','listening','draining','stopped','failed','processing','completed','interrupted',
        'starting','running','exited','pending','settled','unknown','accounting_fault','PASS','FAIL','SKIP'}
EVENTS={'app_start','app_close','status','heartbeat','turn','exception'}
STAGES={'recognizing','reading_question','thinking','searching','reading_webpage','selecting_webpages',
        'thinking_after_read','thinking_after_search','synthesizing','idle','draining','waiting_device','preparing','retry','blocked'}
ERROR_TYPES={'Exception','ValueError','RuntimeError','OSError','FileNotFoundError','PermissionError','ImportError',
    'ModuleNotFoundError','TypeError','KeyError','AttributeError','TclError','VoiceCloudError','ModelError','TimeoutError'}
MODULES={'numpy','sounddevice','scipy','soundfile','torch','torchaudio','silero_vad','sherpa_onnx','onnxruntime',
    'requests','websockets','filelock','PIL','tkinter','mem0','fastembed','qdrant_client','apscheduler','pyarrow','webrtc_audio','ijson'}
NUMBERS={'number','input_audio_seconds','asr_seconds','model_seconds','tts_seconds','elapsed_seconds',
    'first_pcm_from_segment_end_seconds','first_pcm_from_tts_seconds','generated_pcm_bytes','queued_pcm_bytes',
    'synthesized_characters','capture_callbacks','capture_dropped_frames','normal_end_silence_ms',
    'total','accepted','rejected','charged_micro','prompt_tokens','completion_tokens','total_tokens','request_count',
    'exit_code','attempts','line','errno','winerror','http_status','rendered_pcm_bytes','last_server_code',
    'output_pcm_bytes','output_audio_seconds','input_characters','first_pcm_seconds','first_token_seconds','reserved_micro','device_reconnects','device_attempts'}
FLAGS={'played','interrupted','tts_text_complete','tts_drain_completed','output_discarded','quiet_requested',
    'microphone_active','speaker_active','aec_degraded','enabled','awake','review_hold','planning','quiet','reply_streaming'}

def stamp():return datetime.now(timezone.utc).isoformat()

def code(value):
    prefix=value.split(':',1)[0] if isinstance(value,str) else ''
    return prefix if re.fullmatch(r'(?:voice|model|memory|budget|recording|http)_[a-z0-9_]{1,90}',prefix) else None

def identity(value):
    return sha256(value.encode()).hexdigest()[:16] if isinstance(value,str) and value else None

def date(value):
    try:
        d=datetime.fromisoformat(value)
        return d.astimezone(timezone.utc).isoformat() if d.tzinfo else None
    except (TypeError,ValueError,OverflowError):return None

def scalars(value):
    if not isinstance(value,dict):return {}
    result={k:v for k,v in value.items() if (k in NUMBERS and type(v) in (int,float) and math.isfinite(v))
            or (k in FLAGS and type(v) is bool)}
    for key in ('state','status','producer_state'):
        if value.get(key) in STATES:result[key]=value[key]
    if value.get('stage') in STAGES:result['stage']=value['stage']
    for key in ('error_code','error','preparation_error','initiative_feedback_error'):
        if code(value.get(key)):result[key]=code(value[key])
    return result

def call_summary(value):
    if not isinstance(value,dict):return None
    result=scalars(value)
    result['call_id']=(identity(value.get('reservation_id')) if value.get('reservation_id') else
        value.get('call_id') if re.fullmatch(r'[0-9a-f]{16}',str(value.get('call_id',''))) else None)
    result['usage']=scalars(value.get('usage'))
    for key,allowed in [('resource',{'volc.bigasr.sauc.duration','volc.seedasr.sauc.duration','seed-tts-2.0'}),
                        ('model',{'deepseek-flash'}),('speaker',{'zh_female_vv_uranus_bigtts'}),('provider',{'deepseek','doubao'})]:
        if value.get(key) in allowed:result[key]=value[key]
    return result

def turn_summary(value):
    if not isinstance(value,dict):return {}
    result=scalars(value);result['turn_id']=(identity(value['id']) if value.get('id') else
        value.get('turn_id') if re.fullmatch(r'[0-9a-f]{16}',str(value.get('turn_id',''))) else None)
    if value.get('origin') in ('microphone','manual','initiative'):result['origin']=value['origin']
    for key in ('asr_call','model_call'):result[key]=call_summary(value.get(key))
    calls=value.get('tts_calls') if isinstance(value.get('tts_calls'),list) else []
    result['tts_calls']=[call_summary(v) for v in calls if isinstance(v,dict)]
    return result

def state_summary(value):
    if not isinstance(value,dict):return {}
    result=scalars(value);identifier=value.get('session_id')
    result['session_id']=identifier if re.fullmatch(r'[0-9a-f]{16}',str(identifier)) else identity(identifier)
    result['audio']=scalars(value.get('audio'))
    audio=value.get('audio') if isinstance(value.get('audio'),dict) else {}
    result['admission']=scalars(value.get('admission',audio.get('admission')))
    result['wake']=scalars(value.get('wake'));result['initiative']=scalars(value.get('initiative'))
    result['device_switch']=scalars(value.get('device_switch'))
    active=value.get('active') or next((r for r in reversed(value.get('turns',[])) if isinstance(r,dict) and r.get('state')=='processing'),{})
    if not isinstance(active,dict):active={}
    result['active']=scalars(active)
    if isinstance(active,dict) and active.get('stage') in STAGES:result['active']['stage']=active['stage']
    result['playback']=scalars(value.get('playback'))
    result['invariants']={k:(v.get('status') if isinstance(v,dict) else v) for k,v in (value.get('invariants') or {}).items()
        if k in ('conversation_balance','tts_balance','controller_idle','unexpected_events')
        and (v.get('status') if isinstance(v,dict) else v) in ('PASS','FAIL','SKIP')}
    return result

def exception_summary(exc,tb):
    result={'error_type':type(exc).__name__ if type(exc).__name__ in ERROR_TYPES else 'Exception','frames':[]}
    if code(str(exc)):result['error_code']=code(str(exc))
    module=getattr(exc,'name','')
    if isinstance(module,str) and module.split('.')[0] in MODULES:result['module']=module.split('.')[0]
    for key in ('errno','winerror'):
        if type(getattr(exc,key,None)) is int:result[key]=getattr(exc,key)
    while tb is not None:
        name=Path(tb.tb_frame.f_code.co_filename).name
        result['frames'].append({'file':name if re.fullmatch(r'(?:voice_[a-z_]+|run_jarvis_voice_cloud|launch_jarvis_voice_cloud|controller)\.py',name) else 'python-library',
                                 'line':tb.tb_lineno})
        tb=tb.tb_next
    return result

def clean_event(value):
    """Re-project on export too; a modified local log is untrusted input."""
    if not isinstance(value,dict) or value.get('event') not in EVENTS:return None
    result={'event':value['event'],'at':date(value.get('at'))}
    detail=value.get('detail') if isinstance(value.get('detail'),dict) else {}
    if value['event']=='turn':result['detail']=turn_summary(detail)
    elif value['event']=='exception':
        result['detail']=scalars(detail)
        result['detail']['error_type']=detail.get('error_type') if detail.get('error_type') in ERROR_TYPES else 'Exception'
        if detail.get('module') in MODULES:result['detail']['module']=detail['module']
        result['detail']['frames']=[dict(file=f['file'],line=f['line']) for f in detail.get('frames',[])
            if isinstance(f,dict) and type(f.get('line')) is int and isinstance(f.get('file'),str)
            and re.fullmatch(r'(?:voice_[a-z_]+\.py|run_jarvis_voice_cloud\.py|launch_jarvis_voice_cloud\.py|controller\.py|python-library)',f['file'])]
    else:result['detail']=state_summary(detail)
    if value['event']=='app_start':result['detail']['environment']=safe_environment(detail.get('environment',{}))
    return result

def safe_environment(value):
    if not isinstance(value,dict):return {}
    result={}
    for key,pattern in [('build',r'friends-beta-[0-9]{8}'),('build_id',r'[0-9a-f]{16}'),
                        ('package_manifest_sha256',r'[0-9a-f]{64}'),('python',r'[0-9]+\.[0-9]+\.[0-9]+')]:
        if isinstance(value.get(key),str) and re.fullmatch(pattern,value[key]):result[key]=value[key]
    for key,allowed in [('system',{'Windows','Linux','Darwin'}),('machine',{'AMD64','x86_64','x86','arm64','aarch64'})]:
        if value.get(key) in allowed:result[key]=value[key]
    sources=value.get('sources') if isinstance(value.get('sources'),dict) else {}
    result['sources']={n:h for n,h in sources.items() if n in BUILD_FILES and isinstance(h,str) and re.fullmatch(r'[0-9a-f]{64}',h)}
    return result

class DiagnosticSession:
    def __init__(self,home=None):
        self.home=Path(home) if home is not None else voice_home()
        self.folder=self.home/'data/voice_diagnostics'/('run-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-')+uuid.uuid4().hex[:12])
        self.folder.mkdir(parents=True,exist_ok=False)
        self.closed=False;self.last_status=None;self.last_heartbeat=0;self.session_id=None;self.cursor=0
        self.queue=queue.SimpleQueue()
        self.handler=logging.FileHandler(self.folder/'events.jsonl',mode='x',encoding='utf-8')
        self.handler.setFormatter(logging.Formatter('%(message)s'))
        self.write_errors=0
        def failed(record):self.write_errors+=1
        self.handler.handleError=failed
        self.logger=logging.Logger('jarvis.voice.diagnostic.'+uuid.uuid4().hex,logging.INFO)
        self.logger.addHandler(QueueHandler(self.queue));self.logger.propagate=False
        self.listener=QueueListener(self.queue,self.handler);self.listener.start()
        self.emit('app_start',{'status':'starting','environment':environment()})

    def emit(self,event,detail):
        if not self.closed:
            value=clean_event(dict(event=event,at=stamp(),detail=detail))
            if value:self.logger.info(json.dumps(value,ensure_ascii=False,allow_nan=False))

    def observe(self,snapshot):
        active=next((r for r in reversed(snapshot.get('turns',[])) if r.get('state')=='processing'),{})
        device=snapshot.get('device_switch') or {}
        key=(snapshot.get('status'),active.get('id'),active.get('stage'),code(snapshot.get('error_code')),code(snapshot.get('preparation_error')),
            device.get('stage'),device.get('error'))
        if key!=self.last_status:self.emit('status',snapshot);self.last_status=key
        now=time.monotonic()
        if now-self.last_heartbeat>=30:self.emit('heartbeat',snapshot);self.last_heartbeat=now
        if snapshot.get('session_id')!=self.session_id:
            self.session_id=snapshot.get('session_id');self.cursor=0
        rows=snapshot.get('turns',[])
        while self.cursor<len(rows) and rows[self.cursor].get('state') in ('completed','failed'):
            self.emit('turn',rows[self.cursor]);self.cursor+=1

    def exception(self,exc,tb=None):self.emit('exception',exception_summary(exc,tb if tb is not None else exc.__traceback__))

    def close(self):
        if not self.closed:
            self.emit('app_close',{'status':'stopped'});self.closed=True
            self.listener.stop();self.handler.close()

def install():
    global _session,_install_failed
    if _session is not None:return _session
    try:_session=DiagnosticSession()
    except OSError:
        _install_failed=True
        print('Jarvis diagnostic log could not be created; existing launcher logs retained.',file=sys.stderr)
        return None
    previous=sys.excepthook;previous_thread=threading.excepthook
    def uncaught(kind,value,tb):_session.exception(value,tb);previous(kind,value,tb)
    def thread_error(args):_session.exception(args.exc_value,args.exc_traceback);previous_thread(args)
    sys.excepthook=uncaught;threading.excepthook=thread_error
    atexit.register(_session.close)
    return _session

def record_snapshot(snapshot):
    if _session is not None:
        try:_session.observe(snapshot)
        except (ValueError,TypeError,KeyError,AttributeError):
            _session.emit('exception',{'error_type':'ValueError','error_code':'voice_diagnostic_projection_failed'})

def record_exception(exc):
    if _session is not None:_session.exception(exc)

def status_text():
    if _install_failed or (_session is not None and _session.write_errors):return '诊断日志暂时无法写入，请检查磁盘与目录权限。'
    return '运行诊断自动保存在本机，不会上传。' if _session is not None else '诊断可从启动入口启用；仍可导出既有启动记录。'

def attach_tk(root):
    previous=root.report_callback_exception
    def callback(kind,value,tb):
        if _session is not None:_session.exception(value,tb)
        previous(kind,value,tb)
    root.report_callback_exception=callback

def contained(path,home):
    try:return path.resolve().is_relative_to(home.resolve())
    except (OSError,RuntimeError):return False

def recent(home,relative,pattern):
    base=home/relative
    if not contained(base,home):return []
    try:items=[p for p in base.glob(pattern) if p.is_file() and contained(p,home)]
    except OSError:return []
    return sorted(items,key=lambda p:p.stat().st_mtime_ns,reverse=True)[:20]

def read_json(path):
    if path.stat().st_size>16*1024*1024:raise ValueError('diagnostic_source_too_large')
    return json.loads(path.read_text(encoding='utf-8-sig'))

def environment():
    hashes={n:sha256((ROOT/n).read_bytes()).hexdigest() for n in BUILD_FILES if (ROOT/n).is_file()}
    manifest=ROOT/'bundle-manifest.json'
    return dict(build=BUILD_LABEL,build_id=sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()[:16],
        package_manifest_sha256=sha256(manifest.read_bytes()).hexdigest() if manifest.is_file() and manifest.stat().st_size<16*1024*1024 else None,
        sources=hashes,python=platform.python_version(),system=platform.system(),machine=platform.machine())

SHARE_NOTE='诊断包只含结构化运行信息，不含API Key、录音、截图、聊天正文、记忆库及原始控制台日志。没有自动上传。请另附复现步骤、发生时间和实际表现。部分正在写入或损坏的记录可能缺失，见summary.json。'

def export_diagnostics(destination,*,home=None):
    home=Path(home) if home is not None else voice_home()
    destination=Path(destination);summary=dict(schema=1,created_at=stamp(),environment=environment(),excluded_private_data=True,
        selection='latest 20 files per diagnostic category; original local files retained',skipped=0,diagnostic_write_errors=_session.write_errors if _session else None)
    entries={}
    for index,path in enumerate(recent(home,'data/voice_diagnostics','*/events.jsonl'),1):
        try:
            if path.stat().st_size>16*1024*1024:raise ValueError('diagnostic_source_too_large')
            events=[]
            with path.open(encoding='utf-8') as stream:
                for raw in stream:
                    try:value=clean_event(json.loads(raw)) if len(raw)<65536 else None
                    except (ValueError,TypeError,KeyError,AttributeError):value=None
                    if value is None:summary['skipped']+=1
                    else:events.append(value)
            entries[f'events/run-{index:02}.json']=events
        except (OSError,ValueError,TypeError):summary['skipped']+=1
    for index,path in enumerate(recent(home,'data/voice_launcher','*/result.json'),1):
        try:
            raw=read_json(path);value=scalars(raw)
            value.update(started_utc=date(raw.get('started_utc')),finished_utc=date(raw.get('finished_utc')))
            entries[f'launches/run-{index:02}.json']=value
        except (OSError,ValueError,TypeError):summary['skipped']+=1
    for index,path in enumerate(recent(home,'data/voice_realtime','*/state.json'),1):
        try:
            raw=read_json(path);value=state_summary(raw)
            value['turns']=[turn_summary(row) for row in raw.get('turns',[]) if isinstance(row,dict)]
            entries[f'voice/run-{index:02}.json']=value
        except (OSError,ValueError,TypeError,AttributeError):summary['skipped']+=1
    for index,path in enumerate(recent(home,'runtime/bootstrap','install-*.log'),1):
        try:
            if path.stat().st_size>8*1024*1024:raise ValueError('diagnostic_source_too_large')
            body=path.read_text(encoding='utf-8-sig',errors='replace')
            entries[f'bootstrap/install-{index:02}.json']=dict(bytes=path.stat().st_size,
                network_error=bool(re.search(r'timed? out|connection|network|certificate|proxy',body,re.I)),
                dependency_error=bool(re.search(r'No matching distribution|ModuleNotFoundError|ResolutionImpossible|failed to build',body,re.I)),
                permission_error=bool(re.search(r'access.*denied|PermissionError',body,re.I)),
                hash_error='hash mismatch' in body.lower(),disk_full=bool(re.search(r'disk.*full|No space left',body,re.I)))
        except (OSError,ValueError):summary['skipped']+=1
    entries['summary.json']=summary
    with zipfile.ZipFile(destination,'x',compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('请附复现步骤.txt',SHARE_NOTE)
        for name,value in entries.items():archive.writestr(name,json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False))
    return destination

def export_dialog(root,notify=lambda value:None):
    from tkinter import filedialog
    name=filedialog.asksaveasfilename(parent=root,title='导出诊断包（不含Key、录音和聊天正文）',
        initialdir=str(Path.home()/'Desktop'),initialfile='贾维斯诊断-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'.zip',
        defaultextension='.zip',filetypes=[('ZIP诊断包','*.zip')])
    if not name:return
    home=voice_home();finished=queue.Queue();notify('正在导出本地诊断信息，不会上传。')
    def work():
        try:finished.put((True,export_diagnostics(name,home=home)))
        except Exception as exc:finished.put((False,type(exc).__name__))
    threading.Thread(target=work,name='VoiceDiagnosticExport',daemon=False).start()
    def poll():
        try:ok,value=finished.get_nowait()
        except queue.Empty:root.after(100,poll);return
        notify('已导出：'+str(value)+'。请把ZIP和复现步骤发给测试负责人。' if ok else
            '导出未完成（'+value+'）。请选择新的文件名；不会覆盖已有文件。')
    root.after(100,poll)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user-data');parser.add_argument('--output',required=True)
    args=parser.parse_args()
    print(export_diagnostics(args.output,home=Path(args.user_data) if args.user_data else None))

if __name__=='__main__':main()
