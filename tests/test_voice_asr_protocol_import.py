"""A new BYOK installation has no root plaintext provider key."""
from pathlib import Path
import subprocess,sys


def test_protocol_helpers_import_without_loading_legacy_config():
    script='''
import sys,types,struct,gzip,json,asyncio
from unittest.mock import Mock
sys.modules['config']=None
logger=types.ModuleType('utils.logger');logger.get_logger=lambda *a:Mock()
sys.modules['utils.logger']=logger
import asr.volc_core as core
request=core._frame(core._hdr(9,2,1,1),gzip.compress(json.dumps({'result':{'text':'中文'}}).encode()))
kind,flags,result=core._parse_server(request)
assert kind==9 and flags==2 and result['result']['text']=='中文'
assert core._audio_frame(b'\\1\\0'*480,last=True)[:2]==bytes([0x11,0x22])
# The old standalone transport still refuses an absent key before connecting.
config=types.ModuleType('config');config.VOLC_API_KEY='';config.SAMPLE_RATE=16000;sys.modules['config']=config
called=[]
core.websockets.connect=lambda *a,**kw:called.append(True)
from asr.providers import VolcASRProvider
try:VolcASRProvider().load()
except RuntimeError:pass
else:raise AssertionError('legacy load accepted missing key')
try:asyncio.run(core._transcribe_once(b'\\1\\0'*480))
except RuntimeError:pass
else:raise AssertionError('legacy missing key accepted')
assert not called
'''
    result=subprocess.run([sys.executable,'-c',script],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
