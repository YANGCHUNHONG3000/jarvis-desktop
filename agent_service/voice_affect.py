"""Queue/Event proxy: local acoustic work overlaps the existing cloud ASR."""
from dataclasses import dataclass,field
import base64,json,os
from pathlib import Path
import queue,subprocess,sys,threading,uuid
ROOT=Path(__file__).resolve().parents[1]


@dataclass
class Ticket:
    identifier:str=field(default_factory=lambda:uuid.uuid4().hex)
    operation:str='analyze'
    pcm:bytes=b''
    done:threading.Event=field(default_factory=threading.Event)
    value:dict|None=None
    error:str|None=None


class VoiceAffect:
    def __init__(self):
        self.closed=False;self.error=None;self.queue=queue.Queue(maxsize=1)
        folder=ROOT/'data/voice_affect_runtime';folder.mkdir(parents=True,exist_ok=True)
        self.log=(folder/'worker.log').open('ab')
        environment=dict(os.environ,PYTHONIOENCODING='utf-8')
        for key in ('OPENAI_API_KEY','DEEPSEEK_API_KEY','DASHSCOPE_API_KEY','VOLC_API_KEY'):environment.pop(key,None)
        self.process=subprocess.Popen([sys.executable,'-u','-m','agent_service.voice_affect_worker'],cwd=ROOT,
            env=environment,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self.log,text=True,encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        self.thread=threading.Thread(target=self._run,name='AcousticCueRequests',daemon=True);self.thread.start()
        self.ready=Ticket(operation='ready');self.queue.put_nowait(self.ready)

    def _run(self):
        while True:
            ticket=self.queue.get()
            if ticket is None:return
            try:
                request=dict(id=ticket.identifier,op=ticket.operation)
                if ticket.operation=='analyze':request['pcm']=base64.b64encode(ticket.pcm).decode('ascii')
                self.process.stdin.write(json.dumps(request)+'\n');self.process.stdin.flush()
                line=self.process.stdout.readline()
                if not line:raise ValueError('voice_affect_worker_exited')
                response=json.loads(line)
                if response.get('id')!=ticket.identifier or response.get('network_attempts')!=0:raise ValueError('voice_affect_protocol_invalid')
                if not response.get('ok'):raise ValueError(response.get('error','voice_affect_failed'))
                if type(response.get('result')) is not dict:raise ValueError('voice_affect_result_invalid')
                ticket.value=response['result']
            except Exception as error:
                ticket.error=type(error).__name__+':'+str(error);self.error=ticket.error
            finally:ticket.done.set();ticket.pcm=b''

    def prepare(self):
        if not self.ready.done.wait(60):raise ValueError('voice_affect_preparation_timeout')
        if self.ready.error:raise ValueError(self.ready.error)

    def submit(self,pcm):
        ticket=Ticket(pcm=pcm)
        if self.closed or self.error or not self.ready.done.is_set():
            ticket.error=self.error or 'not_ready';ticket.pcm=b'';ticket.done.set();return ticket
        try:self.queue.put_nowait(ticket)
        except queue.Full:ticket.error='busy';ticket.pcm=b'';ticket.done.set()
        return ticket

    def result(self,ticket,timeout=.15):
        if not ticket.done.wait(timeout):return dict(status='late_ignored',emotion_hint='unknown',ticket_id=ticket.identifier)
        if ticket.error:return dict(status='unavailable',emotion_hint='unknown',ticket_id=ticket.identifier)
        return dict(ticket.value,ticket_id=ticket.identifier)

    def diagnostics(self):return dict(ready=self.ready.done.is_set() and not self.error and not self.closed,
        running=self.process.poll() is None,error=self.error,network='offline',cloud_calls=0)

    def close(self):
        if self.closed:return
        self.closed=True
        try:
            if self.process.poll() is None:
                ticket=Ticket(operation='close')
                try:
                    self.queue.put(ticket,timeout=1)
                    if ticket.done.wait(4) and not ticket.error:
                        try:self.process.wait(5)
                        except subprocess.TimeoutExpired:pass
                except queue.Full:pass
                if self.process.poll() is None:self.process.terminate()
            try:self.process.wait(5)
            except subprocess.TimeoutExpired:self.process.kill();self.process.wait(5)
        finally:
            while True:
                try:
                    pending=self.queue.get_nowait()
                    if pending is not None:pending.error='closed';pending.pcm=b'';pending.done.set()
                except queue.Empty:break
            self.queue.put_nowait(None)
            self.thread.join(2)
            for stream in (self.process.stdin,self.process.stdout,self.log):
                try:stream.close()
                except OSError:pass
