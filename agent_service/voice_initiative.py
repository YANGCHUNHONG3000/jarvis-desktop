"""Per-user initiative: model-chosen one-shot reviews, never a fixed contact cron."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import queue
import sqlite3
import sys
import threading
import time
import uuid
from filelock import FileLock

from .voice_paths import data_path
from .voice_initiative_policy import feedback, decision, future_time


def initiative_readiness():
    """No database creation, scheduler thread, microphone or cloud request."""
    import importlib.metadata
    from .voice_paths import ROOT
    folder=data_path('voice_initiative_runtime')
    try:
        marker=json.loads((folder/'installed.json').read_text(encoding='utf-8'))
        versions={d.metadata['Name'].lower():d.version for d in importlib.metadata.distributions(path=[str(folder/'site-packages')])}
        ready=(marker['requirements_sha256']==sha256((ROOT/'requirements-voice-initiative.txt').read_bytes()).hexdigest()
            and versions.get('apscheduler')=='3.11.3' and versions.get('tzlocal')=='5.3.1')
    except (OSError,ValueError,KeyError):ready=False
    path=data_path('voice_initiative/strategy.sqlite3');state={}
    if path.exists():
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
            state=json.loads(db.execute('SELECT value FROM policy WHERE id=1').fetchone()[0])
    return dict(ready=ready,enabled=state.get('enabled',False),quiet=quiet_now(state,time.time()) if state else False,
        dependency='APScheduler3.11.3/date',runtime_scope='user_started_session',paid_calls=0,microphone_opened=False)


def quiet_now(state, now):
    value=state['quiet_until']
    return value=='resume' or isinstance(value,(int,float)) and value>now


class InitiativeStore:
    def __init__(self,path=None,*,clock=time.time):
        self.path=Path(path) if path is not None else data_path('voice_initiative/strategy.sqlite3')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.clock=clock
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY CHECK(id=1),value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT,created REAL NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS reviews (id TEXT PRIMARY KEY,revision INTEGER NOT NULL,status TEXT NOT NULL,receipt TEXT,decision TEXT)')
            state=dict(schema=1,revision=0,enabled=False,quiet_until=None,facts={},next_review_at=None,
                strategy='',last_human_at=None,last_contact_at=None,outcomes=[],error=None,review_hold=False)
            db.execute('INSERT OR IGNORE INTO policy VALUES(1,?)',(json.dumps(state),))

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path,timeout=10)
        try:
            with db:yield db
        finally:db.close()

    def read(self):
        with self.connect() as db:
            return json.loads(db.execute('SELECT value FROM policy WHERE id=1').fetchone()[0])

    def change(self,kind,payload,operation=lambda state:None,*,revision=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state=json.loads(db.execute('SELECT value FROM policy WHERE id=1').fetchone()[0])
            if revision is not None and revision!=state['revision']:
                return None
            operation(state)
            state['revision']+=1
            db.execute('UPDATE policy SET value=? WHERE id=1',(json.dumps(state,ensure_ascii=False),))
            db.execute('INSERT INTO events(created,kind,payload) VALUES(?,?,?)',
                (self.clock(),kind,json.dumps(payload,ensure_ascii=False)))
            return state

    def enable(self,value):
        if type(value) is not bool:raise ValueError('voice_initiative_enable_invalid')
        def update(s):
            s.update(enabled=value,next_review_at=None,error=None,review_hold=False,strategy='')
            s['last_user_revision']=s['revision']+1
        return self.change('user_enabled' if value else 'user_disabled',{'explicit_local_action':True},update)

    def hush(self,*,until='resume',source='user_button'):
        def update(s):s.update(quiet_until=until,next_review_at=None,error=None)
        return self.change('user_quiet',{'source':source,'until':until},update)

    def resume(self):
        return self.change('user_resume',{},lambda s:s.update(quiet_until=None,next_review_at=None,error=None,last_user_revision=s['revision']+1,review_hold=False,strategy=''))

    def user_input(self,text,turn_id):
        now=self.clock()
        def update(s):
            s.update(last_human_at=now,next_review_at=None,error=None,review_hold=True)
            s['last_user_revision']=s['revision']+1
            if s['outcomes']:s['outcomes'][-1]['user_returned']=True
        return self.change('user_input',{'turn_id':turn_id,'text':text},update)

    def accept_feedback(self,value,text,turn_id,revision):
        value=feedback(deepcopy(value),text,self.clock())
        def update(s):
            q=value['quiet']
            if q['mode']=='hold':s['quiet_until']='resume'
            elif q['mode']=='until':s['quiet_until']=future_time(q['until'],self.clock())
            elif q['mode']=='resume':s['quiet_until']=None
            for fact in value['facts']:
                identifier=sha256((turn_id+'\0'+fact['key']+'\0'+fact['evidence']).encode()).hexdigest()
                # New source replaces the same named fact; its audit source remains append-only.
                for old in [k for k,v in s['facts'].items() if v['key']==fact['key']]:del s['facts'][old]
                s['facts'][identifier]={**fact,'turn_id':turn_id,'recorded_at':self.clock()}
            s.update(next_review_at=value['next_review_at'],strategy=value['strategy'],error=None,review_hold=False)
        return self.change('model_feedback',{'turn_id':turn_id,'feedback':value},update,revision=revision)

    def claim_review(self,revision):
        identifier=uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            s=json.loads(db.execute('SELECT value FROM policy WHERE id=1').fetchone()[0])
            if not s['enabled'] or s.get('review_hold') or quiet_now(s,self.clock()) or s['revision']!=revision:return None
            db.execute('INSERT INTO reviews(id,revision,status) VALUES(?,?,?)',(identifier,revision,'running'))
        return identifier

    def save_review(self,identifier,status,receipt,value):
        with self.connect() as db:
            db.execute('UPDATE reviews SET status=?,receipt=?,decision=? WHERE id=? AND status=?',
                (status,json.dumps(receipt,ensure_ascii=False),json.dumps(value,ensure_ascii=False),identifier,'running'))

    def claim_delivery(self,identifier,revision):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            s=json.loads(db.execute('SELECT value FROM policy WHERE id=1').fetchone()[0])
            if s['revision']!=revision or not s['enabled'] or s.get('review_hold') or quiet_now(s,self.clock()):return False
            return db.execute('UPDATE reviews SET status=? WHERE id=? AND status=?',
                ('delivery_started',identifier,'ready')).rowcount==1

    def result(self,identifier,completed,interrupted):
        def update(s):
            s['last_contact_at']=self.clock()
            s['outcomes']=(s['outcomes']+[dict(id=identifier,at=self.clock(),completed=completed,
                interrupted=interrupted,user_returned=False)])[-12:]
        state=self.change('delivery_result',dict(id=identifier,completed=completed,interrupted=interrupted),update)
        with self.connect() as db:
            db.execute('UPDATE reviews SET status=? WHERE id=? AND status=?',
                ('completed' if completed else 'interrupted_or_failed',identifier,'delivery_started'))
        return state


class DateWake:
    """APScheduler owns the one-shot timer; callback only queues a review token."""
    def __init__(self,callback):
        runtime=data_path('voice_initiative_runtime/site-packages')
        if str(runtime) not in sys.path:sys.path.append(str(runtime))
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
        except ImportError:
            raise ValueError('voice_initiative_scheduler_missing') from None
        self.scheduler=BackgroundScheduler(timezone=timezone.utc)
        self.callback=callback
        self.scheduler.start()

    def arm(self,at,revision):
        self.scheduler.remove_all_jobs()
        if at is not None:
            self.scheduler.add_job(self.callback,'date',run_date=datetime.fromtimestamp(at,timezone.utc),
                args=[revision],id='review',replace_existing=True,misfire_grace_time=None,max_instances=1)

    def close(self):
        self.scheduler.shutdown(wait=False)


class VoiceInitiative:
    def __init__(self,*,store=None,model_factory=None,scheduler_factory=DateWake,clock=time.time,notify=lambda:None,
                 memory_directory=None):
        self.clock=clock
        self.store=store if store is not None else InitiativeStore(clock=clock)
        self.model_factory=model_factory
        self.scheduler_factory=scheduler_factory
        self.scheduler=None
        self.notify=notify
        self.lock=threading.RLock()
        self.wakes=queue.Queue();self.ready=queue.Queue()
        self.worker=None;self.closed=False;self.error=None;self.started=False
        self.process_lock=None
        self.memory_directory=Path(memory_directory) if memory_directory is not None else data_path('voice_memory')
        self.memory_synchronized=False

    def sync_memory(self):
        with self.lock:
            if not self.memory_synchronized:
                from .voice_memory_policy import sync_initiative_memory
                sync_initiative_memory(self.store,self.memory_directory)
                self.memory_synchronized=True

    @property
    def busy(self):return self.worker is not None and self.worker.is_alive()

    def context(self):
        self.sync_memory()
        from .voice_memory_policy import filter_profile_sources
        s=filter_profile_sources(self.store.read(),self.memory_directory)
        s['facts']={k:v for k,v in s['facts'].items() if v['expires_at'] is None or
            datetime.fromisoformat(v['expires_at']).timestamp()>self.clock()}
        s['quiet_active']=quiet_now(s,self.clock())
        return s

    def schedule(self,*,review_now=False):
        with self.lock:
            s=self.store.read()
            if self.closed or not self.started or not s['enabled'] or s.get('review_hold'):at=None
            elif s['quiet_until']=='resume':at=None
            else:
                at=self.clock() if review_now else (datetime.fromisoformat(s['next_review_at']).timestamp() if s['next_review_at'] else None)
                if isinstance(s['quiet_until'],(int,float)):
                    at=max(at or s['quiet_until'],s['quiet_until'])
            if self.scheduler is not None:self.scheduler.arm(at,s['revision'])

    def start(self):
        self.sync_memory()
        with self.lock:
            self.started=True
            if not self.store.read()['enabled']:return
            self.process_lock=FileLock(str(self.store.path)+'.session.lock',timeout=0)
            self.process_lock.acquire()
            self.scheduler=self.scheduler_factory(self.wakes.put)
            with self.store.connect() as db:
                unresolved=db.execute("SELECT id FROM reviews WHERE status IN ('running','delivery_started') AND revision>=? LIMIT 1",
                    (self.store.read().get('last_user_revision',0),)).fetchone()
            if unresolved:
                self.store.change('startup_unresolved_preserved',{'id':unresolved[0]},
                    lambda s:s.update(next_review_at=None,error='voice_initiative_prior_unsealed'))
            else:
                state=self.store.read()
                due=(datetime.fromisoformat(state['next_review_at']).timestamp() if state['next_review_at'] else None)
                # A model-selected null means await a user event, including after restart.
                self.schedule(review_now=(due<=self.clock() if due is not None else not bool(state['strategy'])))

    def set_enabled(self,value):
        with self.lock:
            self.store.enable(value)
            if value and self.started and self.scheduler is None:
                self.started=False;self.start()
            else:self.schedule(review_now=value)
        self.notify()

    def hush(self):
        with self.lock:self.store.hush();self.schedule()
        self.notify()

    def resume(self):
        with self.lock:self.store.resume();self.schedule(review_now=True)
        self.notify()

    def invalidate_audio(self):
        with self.lock:
            if self.context()['enabled']:
                self.store.change('new_audio',{},lambda s:s.update(next_review_at=None,review_hold=True))
                self.schedule()

    def observe_user(self,text,turn_id):
        with self.lock:
            s=self.store.user_input(text,turn_id)
            cleaned=text.strip(' 。！!，,？?')
            if cleaned in {'别打扰我','不要打扰我','让我静静','我想静静','保持安静','我想一个人待着','先别主动找我'}:
                s=self.store.hush(source=turn_id)
                self.schedule()
                return s['revision'],True
            self.schedule()
            return s['revision'],False

    def apply_feedback(self,value,text,turn_id,revision,*,with_receipt=False):
        with self.lock:
            accepted=False;error=None
            try:
                s=self.store.accept_feedback(value,text,turn_id,revision)
                accepted=s is not None
            except (ValueError,TypeError,KeyError) as exc:
                code=str(exc) if isinstance(exc,ValueError) else 'voice_initiative_feedback_invalid'
                error=code
                try:json.dumps(value);untrusted=deepcopy(value)
                except (TypeError,ValueError):untrusted=None
                s=self.store.change('invalid_feedback',{'turn_id':turn_id,'error':code,'untrusted_feedback':untrusted},
                    lambda s:s.update(next_review_at=None,error=code,review_hold=True),revision=revision)
            self.schedule()
        self.notify()
        quiet=accepted and value['quiet']['mode'] in ('hold','until')
        if with_receipt:
            return dict(accepted=accepted,quiet=quiet,error=error if error else None if accepted else 'voice_initiative_feedback_stale')
        return quiet

    def current(self,revision):
        s=self.store.read()
        return not self.closed and s['enabled'] and not s.get('review_hold') and not quiet_now(s,self.clock()) and s['revision']==revision

    def poll(self,history,persona,memory=None):
        """Called only at an idle audio boundary. At most one paid review worker."""
        with self.lock:
            if self.closed or self.busy:return None
            try:
                ready=self.ready.get_nowait()
                s=self.store.read()
                if s['enabled'] and not s.get('review_hold') and not quiet_now(s,self.clock()) and s['revision']==ready['revision']:
                    return ready
            except queue.Empty:pass
            token=None
            try:
                while True:token=self.wakes.get_nowait()
            except queue.Empty:pass
            if token is None:return None
            s=self.context()
            if not s['enabled'] or s.get('review_hold') or quiet_now(s,self.clock()) or s['revision']!=token:return None
            identifier=self.store.claim_review(token)
            if identifier is None:return None
            self.worker=threading.Thread(target=self._review,args=(identifier,s,deepcopy(history),deepcopy(persona),memory),
                name='VoiceInitiativeReview',daemon=True)
            self.worker.start()
        return None

    def _review(self,identifier,state,history,persona,memory):
        model=None;value=None;receipt=None
        try:
            if self.model_factory is None:
                from .voice_cloud import VoiceDeepSeekClient
                factory=VoiceDeepSeekClient
            else:factory=self.model_factory
            memory_context=(memory.request('recall',query='用户主动陪伴偏好、作息、明确提醒安排和安静要求') if memory is not None else None)
            with self.lock:
                if self.closed or self.store.read()['revision']!=state['revision']:
                    self.store.save_review(identifier,'stale_before_request',None,None);return
            model=factory(should_stop=lambda:False)
            value=model.decide_initiative(state,history,persona,memory_context=memory_context)
            receipt=deepcopy(model.last_call)
            value=decision(value,state,persona,self.clock())
            if receipt.get('state')!='settled':raise ValueError('voice_initiative_unsettled')
            with self.lock:
                current=self.store.change('model_decision',{'id':identifier,'decision':value},
                    lambda s:s.update(next_review_at=value['next_review_at'],strategy=value['reason'],error=None),revision=state['revision'])
                valid=current is not None and not self.closed
                status=('ready' if value['action']=='speak' else 'wait') if valid else 'stale'
                self.store.save_review(identifier,status,receipt,value)
                if valid:
                    if value['action']=='speak':self.ready.put(dict(id=identifier,revision=current['revision'],decision=value,receipt=receipt))
                    self.schedule()
        except Exception as exc:
            code=str(exc) if isinstance(exc,ValueError) else type(exc).__name__
            self.error=code
            self.store.save_review(identifier,'failed',deepcopy(getattr(model,'last_call',None)),value)
            self.store.change('review_failed',{'id':identifier,'error':code},
                lambda s:s.update(next_review_at=None,error=code,review_hold=True),revision=state['revision'])
            self.schedule()
        finally:
            if model is not None:model.close()
            self.notify()

    def claim(self,ready):
        return self.store.claim_delivery(ready['id'],ready['revision'])

    def delivered(self,ready,completed,interrupted):
        self.store.result(ready['id'],completed,interrupted)
        self.schedule();self.notify()

    def diagnostics(self):
        s=self.context()
        return dict(enabled=s['enabled'],quiet=s['quiet_active'],quiet_until=s['quiet_until'],
            next_review_at=s['next_review_at'],strategy=s['strategy'],profile_facts=len(s['facts']),
            planning=self.busy,error=s['error'],last_contact_at=s['last_contact_at'],review_hold=bool(s.get('review_hold')))

    def close(self):
        with self.lock:
            self.closed=True
            if self.scheduler is not None:self.scheduler.close();self.scheduler=None
        if self.worker is not None:self.worker.join() # Drain admitted paid receipt, never cancel/replay it.
        if self.process_lock is not None:self.process_lock.release();self.process_lock=None
