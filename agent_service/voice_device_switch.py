"""Upper-layer audio route recovery. Old paid work is drained, never replayed."""
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import uuid

from .voice_paths import ROOT,data_path
from .voice_devices import DevicePolicy,selected_device_info,save_devices


class DeviceWatcher:
    def __init__(self):
        self.messages=queue.Queue();self.closed=False;self.latest=None;self.error=None
        self.last_read=time.monotonic()
        folder=data_path('voice_device_monitor')/uuid.uuid4().hex;folder.mkdir(parents=True)
        self.log=(folder/'stderr.log').open('xb')
        env=dict(os.environ,PYTHONIOENCODING='utf-8')
        for key in ('OPENAI_API_KEY','DEEPSEEK_API_KEY','VOLC_API_KEY','DASHSCOPE_API_KEY'):env.pop(key,None)
        self.process=subprocess.Popen([sys.executable,'-u','-m','agent_service.voice_device_watch'],cwd=ROOT,
            env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self.log,text=True,encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.thread=threading.Thread(target=self.read,name='DeviceWatchResults',daemon=True);self.thread.start()

    def read(self):
        try:
            for line in self.process.stdout:
                value=json.loads(line)
                self.last_read=time.monotonic()
                if value.get('schema')!=1:raise ValueError()
                if 'error' in value:self.messages.put(dict(error='voice_device_monitor_unavailable'));break
                if not re.fullmatch(r'[0-9a-f]{64}',value.get('signature','')) or any(type(value.get(k)) is not bool for k in ('ready','input_present','output_present')):raise ValueError()
                self.messages.put(value)
        except (OSError,ValueError,TypeError):self.messages.put(dict(error='voice_device_monitor_invalid'))
        finally:
            if not self.closed:self.messages.put(dict(error='voice_device_monitor_stopped'))

    def poll(self):
        while True:
            try:value=self.messages.get_nowait()
            except queue.Empty:break
            if value.get('error'):self.error=value['error']
            else:self.latest=value
        if not self.closed and time.monotonic()-self.last_read>8:
            self.error='voice_device_monitor_timeout';self.close()
        return self.latest

    def close(self):
        if self.closed:return
        self.closed=True
        try:
            if self.process.poll() is None:
                try:self.process.stdin.write('close\n');self.process.stdin.flush()
                except OSError:pass
                try:self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:self.process.terminate();self.process.wait(timeout=3)
        finally:
            self.thread.join(2)
            for stream in (self.process.stdin,self.process.stdout,self.log):stream.close()


def refresh_backend(runtime=None,startup=None,sd=None):
    if sd is None:import sounddevice as sd
    if startup is not None and startup.busy:raise ValueError('voice_device_startup_busy')
    if runtime is not None:
        for name in ('capture','player'):
            stream=getattr(getattr(runtime,name,None),'_stream',None)
            if stream is not None and not stream.closed:raise ValueError('voice_device_stream_not_closed')
        for owner,name in ((runtime.capture,'_thread'),(runtime.admission,'_thread'),
                           (runtime.player,'_consumer_thread'),(runtime.player,'_monitor_thread')):
            worker=getattr(owner,name,None)
            if worker is not None and worker.is_alive():raise ValueError('voice_device_workers_not_stopped')
    try:convenience=sd.get_stream()
    except RuntimeError:convenience=None
    if convenience is not None and not convenience.closed:
        if convenience.active:raise ValueError('voice_device_stream_not_closed')
        convenience.close()
    if sd.__version__!='0.5.5' or sd._initialized not in (0,1):raise ValueError('voice_device_backend_version')
    if sd._initialized:sd._terminate()
    sd._initialize()
    # Only unsent local audio can remain after all owners have stopped.
    from utils.queues import AudioQueue,VerifiedAudioQueue,PCMQueue,RawAudioQueue
    for fifo in (AudioQueue,VerifiedAudioQueue,PCMQueue,RawAudioQueue):
        while True:
            try:fifo.get_nowait()
            except queue.Empty:break
    return selected_device_info(sd,automatic=True)


class DeviceSwitch:
    def __init__(self,owner,*,watcher_factory=DeviceWatcher,refresh=refresh_backend,clock=time.monotonic):
        self.owner=owner;self.watcher_factory=watcher_factory;self.refresh=refresh;self.clock=clock
        self.watcher=None;self.last=None;self.candidate=None;self.changed_at=0
        self.phase='idle';self.wanted=False;self.was_awake=False;self.error=None;self.reconnects=0
        self.attempts=0;self.hardware_restarts=0;self.due=0;self.closed=False
        self.enabled=DevicePolicy().read()['enabled']
        if self.enabled:self.start_watcher()

    def start_watcher(self):
        try:self.watcher=self.watcher_factory()
        except (OSError,ValueError):self.error='voice_device_monitor_unavailable'

    def started(self):self.wanted=True
    def cancel_resume(self):self.wanted=False

    def manual_start(self):
        self.started()
        if self.watcher is None or self.watcher.error or self.watcher.closed:
            if self.watcher is not None:self.watcher.close()
            self.start_watcher()
        if self.phase=='blocked' or self.phase=='idle' and self.owner.engine is not None and self.owner.engine.done.is_set():self.request()
        self.was_awake=True

    def set_enabled(self,value):
        if not value:
            save_devices(self.owner.device['input_id'],self.owner.device['output_id'])
        DevicePolicy().update(value);self.enabled=value;self.error=None
        if self.watcher is not None:self.watcher.close();self.watcher=None
        if value:
            self.start_watcher();self.last=None;self.request()
        else:self.phase='idle';self.cancel_resume()

    def request(self,reset_failures=True):
        if self.phase=='idle':self.was_awake=bool(getattr(self.owner.engine,'awake',True))
        if reset_failures:self.hardware_restarts=0
        self.phase='draining';self.attempts=0;self.due=0;self.error=None
        if self.owner.startup is not None:self.owner.startup.silence()
        self.owner.stop(device_switch=True)

    @property
    def busy(self):return self.phase!='idle'

    def fail(self,error):
        self.error=error;self.attempts+=1
        self.phase='blocked' if self.attempts>=3 else 'retry'
        self.due=self.clock()+2**self.attempts
        self.owner.status.set('自动重连暂未完成；'+('等待新的设备变化或手动开始。' if self.phase=='blocked' else '正在等待设备就绪。')+' '+error)

    def tick(self):
        ui=self.owner
        if self.closed or not self.enabled:return
        value=self.watcher.poll() if self.watcher is not None else None
        if self.watcher is not None and self.watcher.error:
            self.error=self.watcher.error;value=None
        if value:
            signature=value['signature']
            if self.last is None:self.last=signature
            elif signature!=self.last:
                if signature!=self.candidate:self.candidate=signature;self.changed_at=self.clock()
                elif self.clock()-self.changed_at>=.75:
                    self.last=signature;self.candidate=None;self.request()
            else:self.candidate=None
        if ui.closing or ui.memory_management_pending or ui.memory_manager is not None:return
        engine=ui.engine
        hardware_errors={'voice_realtime_audio_device_stopped','voice_realtime_capture_stopped','voice_realtime_device_changed'}
        if self.phase=='idle' and self.wanted and engine is not None and engine.done.is_set() and engine.error in hardware_errors:
            if self.hardware_restarts>=3:
                self.phase='blocked';self.error='voice_device_repeated_hardware_failure'
                ui.status.set('设备连续启动失败，已暂停自动重连；请检查设备后点击开始。')
                return
            self.hardware_restarts+=1;self.request(reset_failures=False)
        if self.phase=='idle':return
        if ui.prepare_thread.is_alive():return
        if self.phase=='preparing':
            if ui.preparation_error or engine is None:self.fail('voice_device_prepare_failed');return
            self.phase='idle';self.reconnects+=1;self.error=None
            if self.wanted:
                from .voice_cloud import pending_voice_reservations
                if pending_voice_reservations():
                    self.wanted=False;self.error='voice_prior_effect_unknown';ui.status.set('设备已就绪；云调用仍有未知回执，已暂停自动恢复。');return
                if hasattr(engine,'set_awake'):
                    quiet=engine.initiative.context()['quiet_active']
                    engine.set_awake(self.was_awake and not quiet,'audio_device_reconnected')
                ui.start(auto=True)
            else:ui.status.set('设备已更新，麦克风保持关闭。')
            return
        if engine is not None and not engine.done.is_set():
            if engine.thread is None:ui.stop(device_switch=True)
            return
        if ui.startup is not None and ui.startup.busy:return
        if self.phase=='blocked':return
        if value is None or not value['ready']:
            self.phase='waiting_device';ui.status.set('等待可用的麦克风和输出设备，接入后会自动准备。');return
        if self.phase=='retry' and self.clock()<self.due:return
        try:
            device=self.refresh(ui.runtime,ui.startup)
            ui.replace_audio_device(device);self.phase='preparing'
        except Exception as exc:self.fail(str(exc) if isinstance(exc,ValueError) else 'voice_device_reconnect_failed')

    def diagnostics(self):
        return dict(enabled=self.enabled,device_reconnects=self.reconnects,device_attempts=self.attempts,
            stage=self.phase,error=self.error)

    def close(self):
        self.closed=True;self.cancel_resume()
        if self.watcher is not None:self.watcher.close()
