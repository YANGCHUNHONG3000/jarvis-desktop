import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import zipfile

import pytest

from agent_service import voice_diagnostics as d

SECRET='sk-sentinel-key-not-for-sharing-839493489'
PRIVATE='不应进入诊断包的私人对话内容'

def snapshot():
    return dict(status='listening',session_id='a'*32,error_code=None,
        device={'input_name':PRIVATE},memory={'private':PRIVATE},initiative={'strategy':PRIVATE,'enabled':True},
        audio=dict(microphone_active=True,capture_callbacks=12,capture_dropped_frames=0,
            admission={'accepted':1,'last_result':PRIVATE}),
        invariants={'conversation_balance':{'status':'PASS','details':SECRET}},
        turns=[dict(id='b'*32,number=1,state='completed',input=PRIVATE,reply=SECRET,played=True,
            generated_pcm_bytes=24000,first_pcm_from_segment_end_seconds=3.5,
            model_call=dict(state='settled',reservation_id='c'*32,charged_micro=400,
                usage=dict(total_tokens=1000,prompt=SECRET),response=PRIVATE),
            tts_calls=[dict(state='settled',reservation_id='d'*32,charged_micro=300)],sources=[{'url':SECRET}])])

def unpack(path):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        return {n:archive.read(n).decode('utf-8-sig') for n in archive.namelist()}

def test_background_journal_and_export_keep_metrics_but_never_private_payloads(tmp_path):
    session=d.DiagnosticSession(tmp_path)
    value=snapshot();session.observe(value);session.observe(value);session.close()
    raw=(session.folder/'events.jsonl').read_text(encoding='utf-8')
    assert SECRET not in raw and PRIVATE not in raw
    assert len([r for r in map(json.loads,raw.splitlines()) if r['event']=='turn'])==1
    legacy=tmp_path/'data/voice_realtime/old/state.json';legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    (legacy.parent/'raw.pcm').write_bytes(PRIVATE.encode())
    credentials=tmp_path/'credentials';credentials.mkdir();(credentials/'keys.txt').write_text(SECRET)
    launcher=tmp_path/'data/voice_launcher/old';launcher.mkdir(parents=True)
    (launcher/'result.json').write_text(json.dumps(dict(status='failed',exit_code=-1073741819,entry=SECRET,arguments=PRIVATE)))
    (launcher/'stderr.log').write_text(SECRET+PRIVATE,encoding='utf-8')
    exported=unpack(d.export_diagnostics(tmp_path/'share.zip',home=tmp_path))
    body=''.join(exported.values());assert SECRET not in body and PRIVATE not in body
    assert '24000' in body and '3.5' in body and '-1073741819' in body
    events=json.loads(exported['events/run-01.json'])
    turn=next(e['detail'] for e in events if e['event']=='turn')
    assert turn['model_call']['usage']['total_tokens']==1000
    assert turn['turn_id']==d.identity('b'*32) and turn['model_call']['call_id']==d.identity('c'*32)
    heartbeat=next(e['detail'] for e in events if e['event']=='heartbeat')
    assert heartbeat['invariants']=={'conversation_balance':'PASS'}
    assert next(e['detail'] for e in events if e['event']=='app_start')['environment']['build_id']==d.environment()['build_id']
    assert not any(n.endswith(('.pcm','.log','.sqlite3')) for n in exported)

def test_separate_launches_append_and_preserve_prior_log_bytes(tmp_path):
    first=d.DiagnosticSession(tmp_path);first.close();old=(first.folder/'events.jsonl').read_bytes()
    second=d.DiagnosticSession(tmp_path);second.close()
    assert first.folder!=second.folder and (first.folder/'events.jsonl').read_bytes()==old


def test_initial_log_permission_failure_does_not_break_app_and_is_visible(monkeypatch,tmp_path):
    monkeypatch.setattr(d,'_session',None);monkeypatch.setattr(d,'_install_failed',False)
    def denied():raise PermissionError('private path '+SECRET)
    monkeypatch.setattr(d,'DiagnosticSession',denied)
    assert d.install() is None and '无法写入' in d.status_text()


def test_background_disk_failure_is_counted_without_crashing_ui(monkeypatch,tmp_path):
    session=d.DiagnosticSession(tmp_path);monkeypatch.setattr(d,'_session',session)
    class DiskFull:
        def write(self,value):raise OSError('disk write '+SECRET)
        def flush(self):pass
    session.handler.acquire();original=session.handler.stream;session.handler.stream=DiskFull();session.handler.release()
    try:
        session.emit('status',{'status':'ready'})
        until=time.monotonic()+2
        while not session.write_errors and time.monotonic()<until:time.sleep(.005)
        assert session.write_errors>=1 and '无法写入' in d.status_text()
    finally:
        session.handler.acquire();session.handler.stream=original;session.handler.release();session.close()


def test_corrupt_optional_runtime_fields_cannot_break_conversation_poll(monkeypatch,tmp_path):
    session=d.DiagnosticSession(tmp_path);monkeypatch.setattr(d,'_session',session)
    d.record_snapshot({'status':'ready','turns':None});session.close()
    events=list(map(json.loads,(session.folder/'events.jsonl').read_text().splitlines()))
    assert any(e.get('detail',{}).get('error_code')=='voice_diagnostic_projection_failed' for e in events)

def test_processing_turn_is_logged_only_after_terminal_and_new_session_resets_cursor(tmp_path):
    session=d.DiagnosticSession(tmp_path);value=snapshot();value['turns'][0]['state']='processing'
    session.observe(value);value['turns'][0]['state']='failed';session.observe(value)
    value['session_id']='e'*32;value['turns'][0]['id']='f'*32;session.observe(value);session.close()
    events=list(map(json.loads,(session.folder/'events.jsonl').read_text().splitlines()))
    assert len([e for e in events if e['event']=='turn'])==2


def test_background_journal_records_stage_changes_and_waiting_playback_without_transcript(tmp_path):
    session=d.DiagnosticSession(tmp_path);value=snapshot();row=value['turns'][0];row['state']='processing'
    for stage in ['recognizing','thinking','synthesizing']:
        row['stage']=stage;session.observe(value)
    session.close();events=list(map(json.loads,(session.folder/'events.jsonl').read_text().splitlines()))
    assert [e['detail']['active']['stage'] for e in events if e['event']=='status']==['recognizing','thinking','synthesizing']
    assert PRIVATE not in json.dumps(events,ensure_ascii=False) and SECRET not in json.dumps(events)


def test_python_export_retains_bootstrap_error_categories_but_no_log_text(tmp_path):
    folder=tmp_path/'runtime/bootstrap';folder.mkdir(parents=True)
    (folder/'install-0001.log').write_text('Connection timeout and hash mismatch\n'+SECRET,encoding='utf-8')
    files=unpack(d.export_diagnostics(tmp_path/'share.zip',home=tmp_path))
    value=json.loads(files['bootstrap/install-01.json'])
    assert value['network_error'] and value['hash_error'] and SECRET not in ''.join(files.values())

def test_exception_captures_type_line_known_module_without_message_or_locals(tmp_path):
    session=d.DiagnosticSession(tmp_path)
    try:raise ModuleNotFoundError(SECRET+' '+PRIVATE,name='numpy')
    except Exception as exc:session.exception(exc)
    session.close();events=list(map(json.loads,(session.folder/'events.jsonl').read_text().splitlines()))
    detail=next(e['detail'] for e in events if e['event']=='exception')
    assert detail['module']=='numpy' and detail['error_type']=='ModuleNotFoundError' and detail['frames'][0]['line']>0
    assert SECRET not in json.dumps(events) and PRIVATE not in json.dumps(events,ensure_ascii=False)

def test_reexport_of_modified_log_reprojects_instead_of_copying_raw_text(tmp_path):
    folder=tmp_path/'data/voice_diagnostics/run-test';folder.mkdir(parents=True)
    records=[dict(event='turn',at=d.stamp(),detail=dict(input=SECRET,reply=PRIVATE,state='failed',generated_pcm_bytes=0)),
        dict(event=PRIVATE,at=SECRET,detail=PRIVATE)]
    (folder/'events.jsonl').write_text('\n'.join(json.dumps(r,ensure_ascii=False) for r in records)+'\nunfinished',encoding='utf-8')
    files=unpack(d.export_diagnostics(tmp_path/'share.zip',home=tmp_path))
    assert SECRET not in ''.join(files.values()) and PRIVATE not in ''.join(files.values())
    assert json.loads(files['summary.json'])['skipped']==2

def test_existing_export_destination_is_never_overwritten(tmp_path):
    path=tmp_path/'keep.zip';path.write_bytes(b'original user file')
    with pytest.raises(FileExistsError):d.export_diagnostics(path,home=tmp_path)
    assert path.read_bytes()==b'original user file'


def test_provider_failure_keeps_resource_and_numeric_status_without_headers_or_body():
    value=d.call_summary(dict(state='unknown',resource='volc.seedasr.sauc.duration',http_status=200,
        last_server_code=45000001,headers={'X-Api-Key':SECRET},response=PRIVATE))
    assert value['resource']=='volc.seedasr.sauc.duration' and value['last_server_code']==45000001
    assert SECRET not in json.dumps(value) and PRIVATE not in json.dumps(value,ensure_ascii=False)

def test_outside_profile_symlinks_are_not_exported(tmp_path):
    home=tmp_path/'home';home.mkdir();outside=tmp_path/'outside';outside.mkdir()
    (outside/'state.json').write_text(json.dumps(snapshot()))
    folder=home/'data/voice_realtime';folder.mkdir(parents=True)
    try:(folder/'linked').symlink_to(outside,target_is_directory=True)
    except OSError:pytest.skip('OS does not grant local symlink creation')
    files=unpack(d.export_diagnostics(home/'share.zip',home=home))
    assert not any(n.startswith('voice/') for n in files)

def test_export_does_not_import_audio_cloud_or_require_site_packages(tmp_path):
    target=tmp_path/'stdlib.zip'
    script="from agent_service.voice_diagnostics import export_diagnostics;import sys;export_diagnostics(sys.argv[2],home=__import__('pathlib').Path(sys.argv[1]));assert not set(['requests','sounddevice','torch','numpy']) & set(sys.modules)"
    result=subprocess.run([sys.executable,'-S','-c',script,str(tmp_path),str(target)],cwd=d.ROOT,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert 'summary.json' in unpack(target)

def test_main_thread_and_tk_hooks_delegate_and_leave_no_raw_exception_text(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path));monkeypatch.setattr(d,'_session',None)
    seen=[];monkeypatch.setattr(sys,'excepthook',lambda *a:seen.append('main'))
    monkeypatch.setattr(threading,'excepthook',lambda *a:seen.append('thread'))
    session=d.install();exc=ValueError(SECRET)
    sys.excepthook(type(exc),exc,None)
    threading.excepthook(SimpleNamespace(exc_value=exc,exc_traceback=None))
    root=SimpleNamespace(report_callback_exception=lambda *a:seen.append('tk'));d.attach_tk(root)
    root.report_callback_exception(type(exc),exc,None);session.close()
    assert seen==['main','thread','tk']
    assert SECRET not in (session.folder/'events.jsonl').read_text()

def test_installer_bootstrap_fallback_needs_no_python_and_exports_flags_not_raw_logs(tmp_path):
    profile=tmp_path/'profile with spaces';logs=profile/'runtime/bootstrap';logs.mkdir(parents=True)
    (logs/'install-test.log').write_text('Connection timed out. ModuleNotFoundError: numpy\n'+SECRET+PRIVATE,encoding='utf-8')
    target=tmp_path/'fallback.zip'
    application=tmp_path/'extracted app';(application/'installers').mkdir(parents=True)
    script=application/'installers/Export-JarvisLogs.ps1';script.write_bytes((d.ROOT/'installers/Export-JarvisLogs.ps1').read_bytes())
    manifest=b'{"schema":1,"files":{}}';(application/'bundle-manifest.json').write_bytes(manifest)
    result=subprocess.run(['powershell.exe','-NoProfile','-File',str(script),
        '-UserData',str(profile),'-Output',str(target)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    files=unpack(target);body=''.join(files.values());assert SECRET not in body and PRIVATE not in body
    summary=json.loads(files['summary.json'])
    assert summary['bootstrap_only'] and not summary['python_runtime_present']
    assert summary['package_manifest_sha256']==__import__('hashlib').sha256(manifest).hexdigest()
    assert summary['install_logs'][0]['network_error'] and summary['install_logs'][0]['dependency_error']

def test_package_includes_both_diagnostic_entry_points_without_user_data(tmp_path):
    from tools.build_voice_bundle import build
    path=tmp_path/'friends.zip';build(path)
    with zipfile.ZipFile(path) as archive:
        files=set(archive.namelist())
        assert {'JarvisVoice/导出诊断日志.cmd','JarvisVoice/installers/Export-JarvisLogs.ps1',
            'JarvisVoice/agent_service/voice_diagnostics.py','JarvisVoice/朋友测试说明.txt','JarvisVoice/assets/voice_avatar/dragon-chibi.ico'}<=files
        assert not any('/data/' in n or '/credentials/' in n or '/validation/' in n for n in files)
