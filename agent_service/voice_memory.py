"""Queue/Event client for the isolated local Mem0 worker; no new audio imports."""
from dataclasses import dataclass,field
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import uuid

ROOT=Path(__file__).resolve().parents[1]
from .voice_paths import data_path


def memory_readiness():
    runtime=data_path('voice_memory_runtime')
    executable=runtime/'venv/Scripts/python.exe'
    try:
        model=json.loads((runtime/'model.json').read_text(encoding='utf-8'))
        model_present=(model.get('model')=='BAAI/bge-small-zh-v1.5' and model.get('dimensions')==512
            and (Path(model['path'])/'model_optimized.onnx').is_file())
    except (OSError,ValueError,KeyError,TypeError):model_present=False
    return dict(ready=executable.is_file() and model_present,runtime_installed=executable.is_file(),
        local_model_present=model_present,backend='mem0-local',network='offline',
        recent_turns=24,integrity='verified_during_preparation')


@dataclass
class Request:
    operation:str
    arguments:dict
    done:threading.Event=field(default_factory=threading.Event)
    result:object=None
    error:Exception|None=None


class VoiceMemory:
    def __init__(self,directory=None,*,import_legacy=True,timeout=120):
        self.directory=Path(directory) if directory is not None else data_path('voice_memory')
        self.directory.mkdir(parents=True,exist_ok=True)
        executable=data_path('voice_memory_runtime/venv/Scripts/python.exe')
        if not executable.is_file():raise ValueError('voice_memory_runtime_missing')
        self.timeout=timeout;self.queue=queue.Queue();self.closed=False;self.broken=False;self.last_status={}
        self.log=(self.directory/'worker.log').open('ab')
        env=dict(os.environ,PYTHONIOENCODING='utf-8')
        for key in ('OPENAI_API_KEY','DEEPSEEK_API_KEY','DASHSCOPE_API_KEY','VOLC_API_KEY'):env.pop(key,None)
        command=[str(executable),'-u','-m','agent_service.voice_memory_worker','--directory',str(self.directory.resolve())]
        if import_legacy:command.append('--import-legacy')
        self.process=subprocess.Popen(command,cwd=ROOT,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
            stderr=self.log,text=True,encoding='utf-8',creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.io_thread=threading.Thread(target=self._run,name='VoiceMemoryRequests',daemon=True);self.io_thread.start()
        try:self.initial=self.request('restore')
        except Exception:self.close();raise

    def _run(self):
        while True:
            request=self.queue.get()
            if request is None:return
            try:
                identifier=uuid.uuid4().hex
                self.process.stdin.write(json.dumps(dict(id=identifier,op=request.operation,args=request.arguments),ensure_ascii=False)+'\n')
                self.process.stdin.flush()
                line=self.process.stdout.readline()
                if not line:raise ValueError('voice_memory_worker_exited')
                result=json.loads(line)
                if result.get('id')!=identifier or result.get('network_attempts')!=0:
                    raise ValueError('voice_memory_protocol_invalid')
                if not result.get('ok'):raise ValueError('voice_memory_failed:'+str(result.get('error')))
                request.result=result['result']
                if isinstance(request.result,dict) and 'stored_turns' in request.result:self.last_status=request.result
            except Exception as error:request.error=error
            finally:request.done.set()

    def request(self,operation,**arguments):
        if self.closed:raise ValueError('voice_memory_closed')
        request=Request(operation,arguments);self.queue.put(request)
        if not request.done.wait(self.timeout):
            self.broken=True
            self.process.terminate()
            raise ValueError('voice_memory_timeout')
        if request.error is not None:raise request.error
        return request.result

    def close(self):
        if self.closed:return
        try:
            if self.process.poll() is None:
                try:
                    if self.broken:self.process.terminate()
                    else:self.request('close')
                except Exception:self.process.terminate()
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill();self.process.wait(timeout=5)
        finally:
            self.closed=True;self.queue.put(None)
            self.io_thread.join(timeout=3)
            for stream in (self.process.stdin,self.process.stdout,self.log):
                try:stream.close()
                except OSError:pass  # Closing an already broken Windows pipe.
