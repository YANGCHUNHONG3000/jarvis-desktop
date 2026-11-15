"""Local Mem0 adapter, imported only by the isolated memory worker.

SQLite keeps exact conversation receipts; Mem0 owns persistent semantic search.
No cloud inference, audio device or application runtime state lives here.
"""
from hashlib import sha256
import importlib.metadata
import json
from pathlib import Path
import sqlite3
import time
from datetime import datetime,timezone

from fastembed import TextEmbedding
from filelock import FileLock
from mem0 import Memory
from mem0.configs.base import MemoryConfig
from mem0.embeddings.configs import EmbedderConfig
from mem0.embeddings.base import EmbeddingBase
from mem0.llms.configs import LlmConfig
from mem0.llms.base import LLMBase
from mem0.utils.factory import EmbedderFactory,LlmFactory
from pydantic import field_validator

ROOT=Path(__file__).resolve().parents[1]
from .voice_paths import data_path
from .voice_memory_policy import MemoryPolicy
RUNTIME=data_path('voice_memory_runtime')
MODEL='BAAI/bge-small-zh-v1.5'
OWNER='jarvis_local_owner'


class LocalLLMConfig(LlmConfig):
    @field_validator('config')
    @classmethod
    def validate_config(cls,value,info):
        # Mem0's factory registration is public, but 2.2.1's schema still has a
        # fixed provider list. Extend just these explicit local adapters.
        if info.data.get('provider')!='jarvis_no_inference' or value!={'model':'disabled'}:
            raise ValueError('memory_llm_config_invalid')
        return value


class LocalEmbedderConfig(EmbedderConfig):
    @field_validator('config')
    @classmethod
    def validate_config(cls,value,info):
        if info.data.get('provider')!='jarvis_offline' or value!={'model':MODEL,'embedding_dims':512}:
            raise ValueError('memory_embedder_config_invalid')
        return value


class NoInferenceLLM(LLMBase):
    def generate_response(self,*args,**kwargs):
        raise RuntimeError('memory_cloud_inference_forbidden')


class OfflineChineseEmbedding(EmbeddingBase):
    def __init__(self,config):
        super().__init__(config)
        manifest=json.loads((RUNTIME/'model.json').read_text(encoding='utf-8'))
        if manifest.get('model')!=MODEL or manifest.get('dimensions')!=512:
            raise ValueError('memory_model_manifest_invalid')
        path=Path(manifest['path']).resolve()
        if not path.is_relative_to((RUNTIME/'models').resolve()):
            raise ValueError('memory_model_path_invalid')
        for name,info in manifest['files'].items():
            file=(path/name).resolve()
            if not file.is_relative_to((RUNTIME/'models').resolve()) or sha256(file.read_bytes()).hexdigest()!=info['sha256']:
                raise ValueError('memory_model_changed')
        self.model=TextEmbedding(model_name=MODEL,specific_model_path=str(path),threads=2,
            providers=['CPUExecutionProvider'],local_files_only=True)

    def embed(self,text,memory_action=None):
        method=self.model.query_embed if memory_action=='search' else self.model.passage_embed
        return next(iter(method(text))).tolist()


class LocalVoiceMemory:
    def __init__(self,directory,*,import_legacy=False,recent_turns=24):
        self.directory=Path(directory).resolve();self.directory.mkdir(parents=True,exist_ok=True)
        self.lease=FileLock(str(self.directory/'owner.lock'),timeout=0);self.lease.acquire()
        self.db=self.mem=None
        self.recent_turns=recent_turns
        self.index_errors=[]
        try:
            for package,expected in [('mem0ai','2.2.1'),('fastembed','0.9.1'),('qdrant-client','1.20.0')]:
                if importlib.metadata.version(package)!=expected:raise ValueError('memory_dependency_changed:'+package)
            self.db=sqlite3.connect(self.directory/'transcripts.sqlite3',timeout=30)
            self.db.row_factory=sqlite3.Row
            if self.db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('memory_journal_corrupt')
            self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('''CREATE TABLE IF NOT EXISTS turns (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL, user_text TEXT NOT NULL, assistant_text TEXT,
                created_at TEXT NOT NULL, status TEXT NOT NULL,
                source TEXT NOT NULL, source_ref TEXT NOT NULL,
                model_receipt TEXT, user_index_id TEXT, assistant_index_id TEXT)''')
            self.db.commit()
            self.policy=MemoryPolicy(self.db)
            LlmFactory.register_provider('jarvis_no_inference','agent_service.voice_memory_backend.NoInferenceLLM')
            EmbedderFactory.provider_to_class['jarvis_offline']='agent_service.voice_memory_backend.OfflineChineseEmbedding'
            self.mem=Memory(MemoryConfig(
                llm=LocalLLMConfig(provider='jarvis_no_inference',config={'model':'disabled'}),
                embedder=LocalEmbedderConfig(provider='jarvis_offline',config={'model':MODEL,'embedding_dims':512}),
                vector_store={'provider':'qdrant','config':{'collection_name':'voice_turns','path':str(self.directory/'vectors'),
                    'embedding_model_dims':512,'on_disk':True}},
                history_db_path=str(self.directory/'mem0-history.sqlite3'),version='v1.1'))
            if import_legacy:self.import_legacy()
            self.repair_index()
            self.repair_corrections()
        except Exception:
            self.close();raise

    def begin(self,turn_id,session_id,user_text,source='voice',source_ref='',created_at=None):
        if not all(isinstance(x,str) and x for x in (turn_id,session_id,user_text)):
            raise ValueError('memory_turn_invalid')
        old=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
        if old:
            if old['session_id']!=session_id or old['user_text']!=user_text:raise ValueError('memory_turn_conflict')
            return {'turn_id':turn_id,'existing':True}
        with self.db:
            self.db.execute('INSERT INTO turns(turn_id,session_id,user_text,created_at,status,source,source_ref) VALUES(?,?,?,?,?,?,?)',
                (turn_id,session_id,user_text,created_at or datetime.now(timezone.utc).isoformat(),'pending',source,source_ref))
        return {'turn_id':turn_id,'existing':False}

    def begin_proactive(self,turn_id,session_id,reason,event_id):
        if not all(isinstance(x,str) and x for x in (turn_id,session_id,reason,event_id)):
            raise ValueError('memory_proactive_invalid')
        reference=json.dumps(dict(event_id=event_id,reason=reason),ensure_ascii=False)
        old=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
        if old:
            if (old['session_id']!=session_id or old['user_text']!='' or old['source']!='proactive_assistant'
                    or old['source_ref']!=reference):raise ValueError('memory_turn_conflict')
            return {'turn_id':turn_id,'existing':True}
        with self.db:
            self.db.execute('INSERT INTO turns(turn_id,session_id,user_text,created_at,status,source,source_ref) VALUES(?,?,?,?,?,?,?)',
                (turn_id,session_id,'',datetime.now(timezone.utc).isoformat(),'pending','proactive_assistant',reference))
        return {'turn_id':turn_id,'existing':False}

    def reply(self,turn_id,assistant_text,model_receipt):
        if not isinstance(assistant_text,str) or not assistant_text or model_receipt.get('state')!='settled':
            raise ValueError('memory_reply_unverified')
        old=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
        if old is None:raise ValueError('memory_input_missing')
        if old['assistant_text'] not in (None,assistant_text):raise ValueError('memory_reply_conflict')
        if old['assistant_text']==assistant_text:
            if json.loads(old['model_receipt'])!=model_receipt:raise ValueError('memory_receipt_conflict')
            self.index_turn(turn_id);return self.status()
        with self.db:
            self.db.execute('UPDATE turns SET assistant_text=?,model_receipt=?,status=? WHERE turn_id=?',
                (assistant_text,json.dumps(model_receipt,ensure_ascii=False),'generated',turn_id))
        self.index_turn(turn_id)
        return self.status()

    def terminal(self,turn_id,status):
        if status not in ('completed','interrupted','failed'):raise ValueError('memory_terminal_invalid')
        old=self.db.execute('SELECT status FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
        if old is None:raise ValueError('memory_input_missing')
        if old['status'] in ('completed','interrupted','failed') and old['status']!=status:
            raise ValueError('memory_terminal_conflict')
        with self.db:self.db.execute('UPDATE turns SET status=? WHERE turn_id=?',(status,turn_id))
        self.index_turn(turn_id)
        return self.status()

    def index_turn(self,turn_id):
        row=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
        if row is None:raise ValueError('memory_input_missing')
        for role,column,content in [('user','user_index_id',row['user_text']),('assistant','assistant_index_id',row['assistant_text'])]:
            if not content or row[column]:continue
            try:
                metadata={'turn_id':turn_id,'kind':'voice_'+role,'source':row['source'],'source_time':row['created_at']}
                existing=self.mem.get_all(filters={'user_id':OWNER,'turn_id':turn_id,'kind':'voice_'+role},top_k=2)['results']
                if existing:
                    if len(existing)!=1 or existing[0]['memory']!=content:raise ValueError('memory_index_conflict')
                    identifier=existing[0]['id']
                else:
                    added=self.mem.add([{'role':role,'content':content}],user_id=OWNER,metadata=metadata,infer=False)['results']
                    if len(added)!=1:raise ValueError('memory_index_write_incomplete')
                    identifier=added[0]['id']
                with self.db:self.db.execute('UPDATE turns SET '+column+'=? WHERE turn_id=?',(identifier,turn_id))
            except Exception as error:
                self.index_errors.append(type(error).__name__+':'+str(error));return

    def repair_index(self):
        rows=self.db.execute('SELECT turn_id FROM turns WHERE user_index_id IS NULL OR '
            '(assistant_text IS NOT NULL AND assistant_index_id IS NULL) ORDER BY seq').fetchall()
        for row in rows:self.index_turn(row['turn_id'])

    def restore(self):
        views=self.policy.views();rows=[]
        candidates=self.db.execute('''SELECT t.* FROM turns t LEFT JOIN memory_views v ON t.turn_id=v.turn_id
            WHERE t.assistant_text IS NOT NULL OR v.action='correct'
            ORDER BY julianday(COALESCE(v.changed_at,t.created_at)) DESC,t.seq DESC''')
        for original in candidates:
            row=self.policy.project(original,views)
            if row is not None:rows.append(row)
            if len(rows)>=self.recent_turns:break
        rows.reverse();history=[]
        for row in rows:
            suffix='' if row['status']=='completed' else '（该语音回复未完整播完，用户没有听完。）'
            if row['user_text']:history.append({'role':'user','content':row['user_text']})
            if row['assistant_text']:
                history.append({'role':'assistant','content':
                    ('（贾维斯主动联系）' if row['source']=='proactive_assistant' else '')+row['assistant_text']+suffix})
        return dict(history=history,turn_ids=[row['turn_id'] for row in rows],**self.status())

    def recall(self,query,exclude_ids=None):
        started=time.perf_counter();excluded=set(exclude_ids or [])
        if not isinstance(query,str) or not query.strip():raise ValueError('memory_query_empty')
        if self.index_errors:raise ValueError('memory_index_unavailable:'+self.index_errors[-1])
        views=self.policy.views();limit=max(16,len(excluded)*2+12)
        ceiling=max(limit,2*self.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0]+
                    self.db.execute('SELECT COUNT(*) FROM memory_changes').fetchone()[0]+12)
        while True:
            hits=self.mem.search(query,top_k=limit,filters={'user_id':OWNER},threshold=.43,rerank=False)['results']
            results=[];seen=set()
            for hit in hits:
                metadata=hit.get('metadata',{});identifier=metadata.get('turn_id')
                if not identifier or identifier in excluded or identifier in seen:continue
                view=views.get(identifier)
                if view and view['action']=='exclude':continue
                if view and view['action']=='correct':
                    if metadata.get('control_id')!=view['command_id']:continue
                elif metadata.get('kind')=='voice_correction':continue
                original=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(identifier,)).fetchone()
                if original is None:raise ValueError('memory_index_without_source')
                row=self.policy.project(original,views)
                if row is None:continue
                seen.add(identifier)
                results.append(dict(turn_id=identifier,user=row['user_text'],assistant=row['assistant_text'],
                    recorded_at=row['created_at'],status=row['status'],source=row['source'],score=hit.get('score')))
                if len(results)>=6:break
            if len(results)>=6 or len(hits)<limit or limit>=ceiling:break
            limit=min(limit*2,ceiling) # Excluded high-ranking old hits must not starve active records.
        return dict(retrieved=results,elapsed_ms=round((time.perf_counter()-started)*1000,2),
            current_time_utc=datetime.now(timezone.utc).isoformat())

    def repair_corrections(self):
        for row in self.db.execute("""SELECT c.* FROM memory_changes c JOIN memory_views v ON c.command_id=v.command_id
                WHERE c.action='correct' AND c.index_id IS NULL""").fetchall():
            try:
                metadata=dict(turn_id=row['turn_id'],control_id=row['command_id'],kind='voice_correction',
                              source='user_memory_correction',source_time=row['created_at'])
                existing=self.mem.get_all(filters={'user_id':OWNER,'control_id':row['command_id']},top_k=2)['results']
                if existing:
                    if len(existing)!=1 or existing[0]['memory']!=row['correction']:
                        raise ValueError('memory_correction_index_conflict')
                    identifier=existing[0]['id']
                else:
                    added=self.mem.add([{'role':'user','content':row['correction']}],user_id=OWNER,metadata=metadata,infer=False)['results']
                    if len(added)!=1:raise ValueError('memory_correction_index_incomplete')
                    identifier=added[0]['id']
                with self.db:self.db.execute('UPDATE memory_changes SET index_id=? WHERE command_id=?',(identifier,row['command_id']))
            except Exception as exc:
                self.index_errors.append(type(exc).__name__+':'+str(exc));return

    def browse(self,**kwargs):return self.policy.browse(**kwargs)

    def manage(self,**kwargs):
        result=self.policy.change(**kwargs)
        self.repair_corrections()
        return dict(**result,**self.status())

    def export(self):return self.policy.export()

    def status(self):
        return dict(stored_turns=self.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0],
            index_pending=self.db.execute('SELECT COUNT(*) FROM turns WHERE user_index_id IS NULL OR '
                '(assistant_text IS NOT NULL AND assistant_index_id IS NULL)').fetchone()[0],
            index_errors=self.index_errors[-3:],backend='mem0-local',model=MODEL,cloud_calls=0,
            managed_records=self.db.execute('SELECT COUNT(*) FROM memory_views').fetchone()[0],
            correction_index_pending=self.db.execute("""SELECT COUNT(*) FROM memory_changes c JOIN memory_views v
                ON c.command_id=v.command_id WHERE c.action='correct' AND c.index_id IS NULL""").fetchone()[0])

    def import_legacy(self):
        # Read only terminal, microphone-backed conversation records. Synthetic
        # validation lives elsewhere and is never imported into the owner bank.
        paths=sorted(data_path('voice_realtime').glob('*/state.json'),key=lambda p:p.stat().st_mtime)
        for path in paths:
            data=path.read_bytes()
            try:state=json.loads(data)
            except (ValueError,UnicodeError):continue
            if not isinstance(state,dict):continue
            if state.get('audio',{}).get('microphone_opened') is not True:continue
            for turn in state.get('turns',[]):
                if (not isinstance(turn,dict) or turn.get('state') not in ('completed','failed')
                        or not isinstance(turn.get('input'),str) or not turn['input']
                        or not isinstance(turn.get('reply'),str) or not turn['reply']
                        or not isinstance(turn.get('model_call'),dict) or turn['model_call'].get('state')!='settled'):continue
                identifier='legacy:'+path.parent.name+':'+str(turn['id'])
                created=datetime.fromtimestamp(path.stat().st_mtime,timezone.utc).isoformat()
                self.begin(identifier,path.parent.name,turn['input'],source='legacy_microphone',
                    source_ref=json.dumps(dict(path=str(path),sha256=sha256(data).hexdigest(),turn_id=turn['id'])),created_at=created)
                old=self.db.execute('SELECT assistant_text FROM turns WHERE turn_id=?',(identifier,)).fetchone()
                if old['assistant_text'] is None:
                    self.reply(identifier,turn['reply'],turn['model_call'])
                    self.terminal(identifier,'completed' if turn['state']=='completed' and turn.get('played')
                        and not turn.get('interrupted') else 'interrupted')
        fact_path=data_path('memories.json')
        if fact_path.exists():
            from tools.memory import MemoryStore
            facts=MemoryStore(store_path=str(fact_path)).list_memories(limit=2**63-1)
            for fact in facts:
                if not isinstance(fact,dict) or not isinstance(fact.get('text'),str) or not fact['text'].strip():continue
                identifier='legacy-fact:'+sha256(json.dumps(fact,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                self.begin(identifier,'legacy-explicit-facts',fact['text'],source='legacy_explicit_memory',
                    source_ref=str(fact_path)+'#'+str(fact.get('id','')),created_at=fact.get('created_at'))

    def close(self):
        try:
            if self.mem is not None:
                self.mem.vector_store.client.close();self.mem.close();self.mem=None
            if self.db is not None:self.db.close();self.db=None
        finally:
            self.lease.release()
