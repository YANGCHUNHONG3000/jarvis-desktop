import json
import threading
from types import SimpleNamespace as N

import pytest

from agent_service.voice_devices import DevicePolicy,save_devices,selected_device_info
from agent_service.voice_device_switch import DeviceSwitch,refresh_backend
from agent_service.voice_device_watch import snapshot


class Devices:
    __version__='0.5.5'
    def __init__(self):self._initialized=1;self.default=N(device=[0,1]);self.calls=[]
    def query_hostapis(self):return [{'name':'MME'}]
    def query_devices(self,index=None):
        rows=[dict(name='麦克风A',hostapi=0,max_input_channels=1,max_output_channels=0),
              dict(name='耳机A',hostapi=0,max_input_channels=0,max_output_channels=2),
              dict(name='麦克风B',hostapi=0,max_input_channels=1,max_output_channels=0),
              dict(name='耳机B',hostapi=0,max_input_channels=0,max_output_channels=2)]
        return rows if index is None else rows[index]
    def check_input_settings(self,**kwargs):self.calls.append(('input',kwargs))
    def check_output_settings(self,**kwargs):self.calls.append(('output',kwargs))
    def get_stream(self):raise RuntimeError('No convenience stream')
    def _terminate(self):self.calls.append('terminate');self._initialized=0
    def _initialize(self):self.calls.append('initialize');self._initialized=1;self.default.device=[2,3]


def test_auto_mode_follows_defaults_without_rewriting_saved_fixed_choice(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path));sd=Devices()
    save_devices(0,1,sd);path=tmp_path/'data/voice_devices.json';original=path.read_bytes()
    DevicePolicy().update(True);sd.default.device=[2,3]
    assert selected_device_info(sd)['input_name']=='麦克风B' and path.read_bytes()==original
    DevicePolicy().update(False);assert selected_device_info(sd)['input_name']=='麦克风A'


def test_new_profile_auto_default_legacy_manual_preserved_and_corrupt_policy_rejected(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path));policy=DevicePolicy()
    assert policy.read()['enabled']
    save_devices(0,1,Devices());assert not policy.read()['enabled']
    policy.update(True);policy.path.write_text('{"schema":1,"enabled":"yes"}')
    with pytest.raises(ValueError,match='policy_invalid'):policy.read()


@pytest.mark.parametrize('problem',['stream','worker','version','shared'])
def test_backend_refresh_never_terminates_live_stream_or_workers(problem):
    sd=Devices();runtime=N(capture=N(_stream=None,_thread=None),admission=N(_thread=None),
        player=N(_stream=None,_consumer_thread=None,_monitor_thread=None))
    if problem=='stream':runtime.capture._stream=N(closed=False,active=True)
    elif problem=='worker':runtime.admission._thread=N(is_alive=lambda:True)
    elif problem=='version':sd.__version__='unknown'
    else:sd._initialized=2
    with pytest.raises(ValueError):refresh_backend(runtime,sd=sd)
    assert 'terminate' not in sd.calls and 'initialize' not in sd.calls


def test_refresh_resolves_new_default_ids_only_after_safe_backend_reinitialization():
    sd=Devices();device=refresh_backend(sd=sd)
    assert sd.calls[:2]==['terminate','initialize'] and sd._initialized==1
    assert device['input_id']==2 and device['output_id']==3


def test_coreaudio_snapshot_contains_only_hash_and_availability_no_names_or_ids():
    microphone=N(id='private-mic-id',name='private-name');speaker=N(id='private-spk-id',name='private-name')
    sc=N(default_microphone=lambda:microphone,default_speaker=lambda:speaker)
    value=snapshot(sc);assert value['ready'] and len(value['signature'])==64
    assert 'private-' not in json.dumps(value)
    old=value['signature'];speaker.id='other';assert snapshot(sc)['signature']!=old


class Watch:
    error=None
    def __init__(self):self.value=dict(signature='a'*64,ready=True);self.closed=False
    def poll(self):return dict(self.value)
    def close(self):self.closed=True


def engine(awake=True):
    value=N(done=threading.Event(),error=None,thread=object(),awake=awake,initiative=N(context=lambda:{'quiet_active':False}))
    value.set_awake=lambda awake,reason:setattr(value,'awake',awake)
    return value


def rig(monkeypatch,tmp_path,refresh=None):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path));DevicePolicy().update(True)
    from agent_service import voice_cloud
    monkeypatch.setattr(voice_cloud,'pending_voice_reservations',lambda:[])
    now=[0.];watch=Watch();events=[];alive=[False]
    ui=N(engine=engine(),runtime=None,startup=None,closing=False,memory_management_pending=False,memory_manager=None,
         prepare_thread=N(is_alive=lambda:alive[0]),preparation_error=None,status=N(set=lambda text:events.append(('status',text))))
    def stop(device_switch=False):
        events.append(('stop',device_switch))
        if not device_switch:ui.switch.cancel_resume()
        if ui.engine is not None and ui.engine.thread is None:ui.engine.thread=object();ui.engine.done.set()
    def replace(device):
        events.append(('replace',device));ui.engine=engine();ui.engine.thread=None;alive[0]=True
    def start(auto=False):events.append(('start',auto));ui.engine.thread=object()
    ui.stop=stop;ui.replace_audio_device=replace;ui.start=start
    def fresh(*a):events.append('refresh');return {'input_id':2,'output_id':3}
    switch=DeviceSwitch(ui,watcher_factory=lambda:watch,refresh=refresh or fresh,clock=lambda:now[0]);ui.switch=switch
    return ui,switch,watch,events,alive,now


def test_endpoint_debounce_drains_inflight_old_engine_before_rebuild_and_resumes(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.started();s.tick()
    w.value['signature']='b'*64;s.tick();assert not any(x=='refresh' for x in log)
    now[0]=1;s.tick();assert ('stop',True) in log and 'refresh' not in log
    # Even after detecting a new device, old admitted requests must finish.
    s.tick();assert 'refresh' not in log
    ui.engine.done.set();s.tick();assert 'refresh' in log and s.phase=='preparing'
    s.tick();assert not any(isinstance(x,tuple) and x[0]=='start' for x in log)
    alive[0]=False;s.tick();assert ('start',True) in log and s.reconnects==1


@pytest.mark.parametrize('cancel',[False,True])
def test_never_started_or_explicitly_stopped_session_does_not_reopen_mic(monkeypatch,tmp_path,cancel):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path)
    if cancel:s.started()
    s.request();s.cancel_resume();ui.engine.done.set();s.tick();alive[0]=False;s.tick()
    assert not any(isinstance(x,tuple) and x[0]=='start' for x in log)


def test_standby_and_explicit_quiet_remain_not_awake_after_reconnect(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.started();s.request();ui.engine.done.set();s.tick()
    ui.engine.initiative.context=lambda:{'quiet_active':True};alive[0]=False;s.tick()
    assert ('start',True) in log and not ui.engine.awake


def test_unknown_cloud_receipt_prevents_automatic_resume_after_local_recovery(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.started();s.request();ui.engine.done.set();s.tick();alive[0]=False
    from agent_service import voice_cloud
    monkeypatch.setattr(voice_cloud,'pending_voice_reservations',lambda:[{'state':'unknown'}])
    s.tick();assert s.error=='voice_prior_effect_unknown' and not any(isinstance(x,tuple) and x[0]=='start' for x in log)


def test_local_preparation_failure_backs_off_only_three_times_until_new_hardware_event(monkeypatch,tmp_path):
    calls=[]
    def broken(*a):calls.append(True);raise ValueError('voice_device_unavailable')
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path,broken);s.request();ui.engine.done.set()
    for t in [0,1,2,3,6,7,10,100]:now[0]=t;s.tick()
    assert len(calls)==3 and s.phase=='blocked'
    w.value['signature']='b'*64;s.tick();now[0]=101;s.tick()
    assert len(calls)==4


def test_missing_devices_wait_without_retry_spinning_and_new_endpoint_recovers(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);w.value['ready']=False;s.request();ui.engine.done.set()
    for _ in range(100):s.tick()
    assert s.phase=='waiting_device' and 'refresh' not in log
    w.value.update(ready=True,signature='b'*64);s.tick();now[0]=1;s.tick()
    assert 'refresh' in log


def test_memory_management_and_unfinished_startup_prevent_backend_refresh(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.request();ui.engine.done.set();ui.memory_manager=object();s.tick()
    assert 'refresh' not in log
    ui.memory_manager=None;ui.startup=N(busy=True);s.tick();assert 'refresh' not in log
    ui.startup.busy=False;s.tick();assert 'refresh' in log


def test_stable_endpoint_does_not_restart_and_close_cancels_pending_resume(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.started()
    for _ in range(100):s.tick()
    assert 'refresh' not in log and not any(isinstance(x,tuple) and x[0]=='stop' for x in log)
    s.close();s.tick();assert w.closed and not s.wanted


def test_repeated_real_stream_start_failure_is_bounded_and_manual_start_can_retry(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);s.started();s.tick()
    for _ in range(3):
        ui.engine.done.set();ui.engine.error='voice_realtime_audio_device_stopped'
        s.tick();assert s.phase=='preparing'
        alive[0]=False;s.tick()
    ui.engine.done.set();ui.engine.error='voice_realtime_audio_device_stopped'
    for _ in range(100):s.tick()
    assert s.phase=='blocked' and s.hardware_restarts==3 and log.count('refresh')==3
    s.manual_start();assert s.phase=='draining' and s.wanted and s.hardware_restarts==0
    s.tick();assert log.count('refresh')==4


def test_device_absence_is_a_valid_private_snapshot_not_a_monitor_failure():
    def absent():raise RuntimeError('No default endpoint')
    value=snapshot(N(default_microphone=absent,default_speaker=absent))
    assert not value['ready'] and not value['input_present'] and not value['output_present']


def test_monitor_timeout_closes_only_its_own_helper(monkeypatch):
    import queue
    from agent_service import voice_device_switch as module
    watcher=module.DeviceWatcher.__new__(module.DeviceWatcher)
    watcher.messages=queue.Queue();watcher.closed=False;watcher.latest=None;watcher.error=None;watcher.last_read=0
    closed=[];watcher.close=lambda:closed.append(True)
    monkeypatch.setattr(module.time,'monotonic',lambda:9)
    assert watcher.poll() is None and closed and watcher.error=='voice_device_monitor_timeout'


def test_explicit_start_after_completed_stop_prepares_a_fresh_session(monkeypatch,tmp_path):
    ui,s,w,log,alive,now=rig(monkeypatch,tmp_path);ui.engine.done.set();ui.engine.awake=False
    s.manual_start();s.tick();assert s.phase=='preparing' and s.wanted and 'refresh' in log and s.was_awake
    alive[0]=False;s.tick();assert ui.engine.awake
