import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import pytest
from agent_service import voice_devices as devices, voice_credentials as credentials
from agent_service.voice_paths import data_path, voice_home, ROOT


class Devices:
    def __init__(self):
        self.default=SimpleNamespace(device=[0,1])
        self.items=[dict(name='USB麦克风',hostapi=0,max_input_channels=1,max_output_channels=0),
                    dict(name='蓝牙耳机',hostapi=0,max_input_channels=0,max_output_channels=2)]
        self.checked=[]
    def query_devices(self,index=None):
        return self.items if index is None else self.items[index]
    def query_hostapis(self):
        return [{'name':'Windows WASAPI'}]
    def check_input_settings(self,**kwargs):
        self.checked.append(('input',kwargs))
    def check_output_settings(self,**kwargs):
        self.checked.append(('output',kwargs))


def test_generic_devices_and_reordered_ids(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    sd=Devices()
    devices.save_devices(0,1,sd)
    sd.items.reverse()
    result=devices.selected_device_info(sd)
    assert result=={'input_id':1,'input_name':'USB麦克风','output_id':0,'output_name':'蓝牙耳机'}
    assert [x[1]['samplerate'] for x in sd.checked]==[16000,24000]


@pytest.mark.parametrize('change',['missing','ambiguous','bad_schema','bool_schema','invalid_json'])
def test_saved_device_never_silently_falls_back(monkeypatch,tmp_path,change):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    sd=Devices(); devices.save_devices(0,1,sd)
    path=data_path('voice_devices.json')
    if change=='missing':
        sd.items[0]['name']='另一个麦克风'
    elif change=='ambiguous':
        sd.items.append(dict(sd.items[0]))
    elif change=='bad_schema':
        path.write_text('{"schema":2}')
    elif change=='bool_schema':
        value=json.loads(path.read_text(encoding='utf-8'));value['schema']=True
        path.write_text(json.dumps(value))
    else:
        path.write_text('invalid')
    with pytest.raises(ValueError,match='voice_selected_device_missing_or_ambiguous'):
        devices.selected_device_info(sd)
    assert not sd.checked


def test_legacy_paths_and_default_device(monkeypatch):
    monkeypatch.delenv('JARVIS_VOICE_HOME',raising=False)
    assert voice_home()==ROOT
    assert devices.selected_device_info(Devices())['input_name']=='USB麦克风'


@pytest.mark.parametrize('path',['relative/path','\\\\server\\share'])
def test_profile_requires_local_absolute_path(monkeypatch,path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',path)
    with pytest.raises(ValueError,match='voice_profile_path_invalid'):
        voice_home()


def test_new_profile_cannot_overwrite_legacy_installation(monkeypatch):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(ROOT))
    with pytest.raises(ValueError,match='voice_profile_conflicts_with_installation'):
        voice_home()


@pytest.mark.parametrize('change',['none','hash','outside'])
def test_listening_reuses_verified_pcm_and_closes_generator(monkeypatch,tmp_path,change):
    from hashlib import sha256
    from agent_service import voice_onboarding as setup,voice_companion as companion
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    folder=data_path('voice_setup/cloud-example');folder.mkdir(parents=True)
    path=folder/'speaker.pcm';path.write_bytes(b'\1\0'*100)
    receipt=dict(fingerprint='bound',speaker_pcm=str(path),speaker_sha256=sha256(path.read_bytes()).hexdigest())
    if change=='hash':
        receipt['speaker_sha256']='0'*64
    if change=='outside':
        receipt['speaker_pcm']=str(tmp_path/'outside.pcm')
    data_path('voice_setup/cloud-ready.json').write_text(json.dumps(receipt))
    monkeypatch.setattr(setup,'fingerprint',lambda:'bound')
    monkeypatch.setattr(companion,'device_info',lambda:{})
    seen=[]
    def play(chunks,device,stop):
        seen.append(b''.join(chunks));chunks.close();return {'played':True}
    monkeypatch.setattr(companion,'play_pcm',play)
    window=setup.SetupWindow.__new__(setup.SetupWindow)
    window.work=lambda operation:operation()
    if change=='none':
        window.listen();assert seen==[path.read_bytes()]
    else:
        with pytest.raises(ValueError):window.listen()
        assert not seen


@pytest.mark.skipif(os.name!='nt',reason='Windows DPAPI')
def test_actual_dpapi_ciphertext_and_no_plaintext_fallback(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    one,two='sk-test-'+('a'*40),'doubao-test-'+('b'*40)
    credentials.save_keys(one,two)
    path=tmp_path/'credentials/voice-keys.dpapi'
    first=path.read_bytes()
    assert one.encode() not in first and two.encode() not in first
    assert credentials.read_key(ROOT/'DEEPSEEK_API_KEY.txt')==one
    credentials.save_keys('',two+'c')
    assert credentials.load_keys()=={'deepseek':one,'doubao':two+'c'}
    path.write_bytes(first[:-8]+b'bad bytes')
    with pytest.raises(ValueError,match='voice_credentials_unavailable'):
        credentials.read_key(ROOT/'DEEPSEEK_API_KEY.txt')


def test_probe_requires_explicit_consent_before_imports_or_files(monkeypatch,tmp_path):
    monkeypatch.setenv('JARVIS_VOICE_HOME',str(tmp_path))
    from agent_service.voice_onboarding import cloud_probe,safe_error
    with pytest.raises(ValueError,match='voice_explicit_consent_required'):
        cloud_probe()
    assert not list(tmp_path.iterdir())
    assert safe_error(ValueError('secret sk-abc https://example/key'))=='voice_setup_failed'


def test_new_profile_check_no_credentials_no_api_no_wizard(tmp_path):
    run=subprocess.run([sys.executable,'run_jarvis_voice_cloud.py','--check','--user-data',str(tmp_path)],
        cwd=ROOT,capture_output=True,text=True,encoding='utf-8')
    assert run.returncode==2
    result=json.loads(run.stdout)
    assert result['ready'] is False and result['microphone_opened'] is False and result['paid_calls']==0
    assert not list(tmp_path.iterdir())


def test_real_config_isolated_blank_ledger_and_policy_in_fresh_process(tmp_path):
    code='''
import json,sqlite3
from types import SimpleNamespace
from agent_service import voice_devices as devices
devices.inventory=lambda sd=None:[dict(id=0,name='USB',host='host',input=True,output=False),dict(id=1,name='耳机',host='host',input=False,output=True)]
from agent_service.voice_onboarding import configure
from agent_service.voice_onboarding import fingerprint
from agent_service.voice_cloud import DEFAULT_LEDGER,VoiceLedger,PERMISSION,read_permission
from agent_service.voice_paths import data_path,ROOT
configure('sk-'+('a'*40),'doubao-'+('b'*40),0,1,consent=True,headphones=True,asr_resource='volc.seedasr.sauc.duration')
first = fingerprint()
configure('','',0,1,consent=True,headphones=True,asr_resource='volc.seedasr.sauc.duration')
assert first == fingerprint()  # Reaffirming authorization does not buy another probe.
assert DEFAULT_LEDGER.is_relative_to(data_path())
assert read_permission()['asr_resource']=='volc.seedasr.sauc.duration'
with sqlite3.connect(DEFAULT_LEDGER) as db: assert db.execute('select count(*) from reservations').fetchone()[0]==0
ledger=VoiceLedger('llm'); assert ledger._effective_limit() is None
assert not list(data_path('voice_memory').iterdir())
assert not (data_path()/'memories.json').exists()
assert not (data_path().parent/'DEEPSEEK_API_KEY.txt').exists()
from agent_service.voice_onboarding import cloud_probe
unknown = VoiceLedger('asr').reserve(1,'unresolved-test-only')
try:
 cloud_probe(consent=True)
except ValueError as exc:
 assert str(exc)=='voice_prior_effect_unknown'
else:
 raise AssertionError('unknown effect was replayed')
assert VoiceLedger('asr').snapshot()['held_micro']==1
print('isolated')
'''
    run=subprocess.run([sys.executable,'-c',code],cwd=ROOT,
        env=dict(os.environ,JARVIS_VOICE_HOME=str(tmp_path)),capture_output=True,text=True,encoding='utf-8')
    assert run.returncode==0,run.stderr
    assert run.stdout.strip()=='isolated'
