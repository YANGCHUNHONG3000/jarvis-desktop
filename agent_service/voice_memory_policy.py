"""Local user decisions layered over immutable voice transcripts, no inference."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3


def source_hash(row):
    fields=('turn_id','session_id','user_text','assistant_text','created_at','status','source','source_ref','model_receipt')
    return sha256(json.dumps({k:row[k] for k in fields},ensure_ascii=False,sort_keys=True).encode()).hexdigest()


class MemoryPolicy:
    def __init__(self, db):
        self.db=db
        db.executescript('''
            CREATE TABLE IF NOT EXISTS memory_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, command_id TEXT NOT NULL UNIQUE,
                turn_id TEXT NOT NULL, action TEXT NOT NULL, correction TEXT,
                source_sha256 TEXT NOT NULL, previous_revision INTEGER NOT NULL,
                created_at TEXT NOT NULL, index_id TEXT);
            CREATE TABLE IF NOT EXISTS memory_views (
                turn_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, action TEXT NOT NULL,
                correction TEXT, command_id TEXT NOT NULL, changed_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS memory_changes_turn_seq ON memory_changes(turn_id,seq);
        ''')
        db.commit()

    def views(self):
        rows=self.db.execute('''SELECT v.*,c.source_sha256,c.previous_revision,c.action AS audit_action,
            c.correction AS audit_correction FROM memory_views v
            LEFT JOIN memory_changes c ON c.command_id=v.command_id''').fetchall()
        result={}
        for r in rows:
            if (r['action'] not in {'original','exclude','correct'} or r['previous_revision'] is None
                    or r['revision']!=r['previous_revision']+1 or r['action']!=r['audit_action']
                    or r['correction']!=r['audit_correction']):
                raise ValueError('memory_management_corrupt')
            result[r['turn_id']]=dict(r)
        latest={r['turn_id']:r['command_id'] for r in self.db.execute('''SELECT c.turn_id,c.command_id FROM memory_changes c
            WHERE c.seq=(SELECT MAX(x.seq) FROM memory_changes x WHERE x.turn_id=c.turn_id)''')}
        if latest!={k:v['command_id'] for k,v in result.items()}:raise ValueError('memory_management_incomplete')
        return result

    def project(self, row, views=None):
        original=dict(row)
        view=(self.views() if views is None else views).get(row['turn_id'])
        if view and view['source_sha256']!=source_hash(row):raise ValueError('memory_managed_source_changed')
        if view and view['action']=='exclude':return None
        if view and view['action']=='correct':
            original.update(user_text=view['correction'],assistant_text=None,status='user_corrected',
                            source='user_memory_correction',created_at=view['changed_at'],
                            source_ref=json.dumps({'original_turn_id':row['turn_id'],'command_id':view['command_id']}))
        return original

    def browse(self, *, query='', before=None, limit=50):
        if type(query) is not str or type(limit) is not int or not 1<=limit<=100:
            raise ValueError('memory_browse_invalid')
        if before is not None and (type(before) is not int or before<1):
            raise ValueError('memory_browse_cursor_invalid')
        # Literal substring search, not SQL wildcards; original and correction
        # are both searchable so the user can review related old mentions.
        sql='''SELECT t.* FROM turns t LEFT JOIN memory_views v ON v.turn_id=t.turn_id
            WHERE (? IS NULL OR t.seq < ?) AND
            (? = '' OR instr(t.user_text,?)>0 OR instr(COALESCE(t.assistant_text,''),?)>0
             OR instr(COALESCE(v.correction,''),?)>0) ORDER BY t.seq DESC LIMIT ?'''
        rows=self.db.execute(sql,(before,before,query,query,query,query,limit+1)).fetchall()
        views=self.views();items=[]
        for row in rows[:limit]:
            v=views.get(row['turn_id'])
            items.append(dict(seq=row['seq'],turn_id=row['turn_id'],recorded_at=row['created_at'],
                source=row['source'],source_ref=row['source_ref'],status=row['status'],
                original_user=row['user_text'],original_assistant=row['assistant_text'],
                original_sha256=source_hash(row),revision=v['revision'] if v else 0,
                action=v['action'] if v else 'original',correction=v['correction'] if v else None,
                changed_at=v['changed_at'] if v else None))
        return dict(items=items,next_before=items[-1]['seq'] if len(rows)>limit else None,
                    total_records=self.db.execute('SELECT COUNT(*) FROM turns').fetchone()[0])

    def change(self, *, turn_id, action, expected_revision, original_sha256, command_id, correction=None):
        if (action not in {'original','exclude','correct'} or type(turn_id) is not str or not turn_id
                or type(command_id) is not str or not command_id or len(command_id)>128
                or type(expected_revision) is not int or expected_revision<0):
            raise ValueError('memory_change_invalid')
        if action=='correct':
            if type(correction) is not str or not correction.strip():raise ValueError('memory_correction_empty')
            correction=correction.strip()
        elif correction is not None:raise ValueError('memory_correction_unexpected')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            old=self.db.execute('SELECT * FROM memory_changes WHERE command_id=?',(command_id,)).fetchone()
            if old:
                if (old['turn_id'],old['action'],old['correction'],old['source_sha256'],old['previous_revision']) != (
                        turn_id,action,correction,original_sha256,expected_revision):
                    raise ValueError('memory_change_id_conflict')
                return dict(command_id=command_id,existing=True,revision=expected_revision+1)
            row=self.db.execute('SELECT * FROM turns WHERE turn_id=?',(turn_id,)).fetchone()
            if row is None:raise ValueError('memory_source_missing')
            view=self.db.execute('SELECT * FROM memory_views WHERE turn_id=?',(turn_id,)).fetchone()
            if (view['revision'] if view else 0)!=expected_revision:raise ValueError('memory_revision_changed')
            if source_hash(row)!=original_sha256:raise ValueError('memory_source_changed')
            at=datetime.now(timezone.utc).isoformat()
            self.db.execute('''INSERT INTO memory_changes(command_id,turn_id,action,correction,
                source_sha256,previous_revision,created_at) VALUES(?,?,?,?,?,?,?)''',
                (command_id,turn_id,action,correction,original_sha256,expected_revision,at))
            self.db.execute('''INSERT INTO memory_views VALUES(?,?,?,?,?,?) ON CONFLICT(turn_id)
                DO UPDATE SET revision=excluded.revision,action=excluded.action,correction=excluded.correction,
                command_id=excluded.command_id,changed_at=excluded.changed_at''',
                (turn_id,expected_revision+1,action,correction,command_id,at))
        return dict(command_id=command_id,existing=False,revision=expected_revision+1)

    def export(self):
        # No keys, logs, DPAPI bytes or unrelated databases are reachable here.
        return dict(schema=1,kind='jarvis_voice_memory_archive',exported_at=datetime.now(timezone.utc).isoformat(),
            physical_deletion=False,records=[dict(r) for r in self.db.execute('SELECT * FROM turns ORDER BY seq')],
            changes=[dict(r) for r in self.db.execute('SELECT * FROM memory_changes ORDER BY seq')],
            views=list(self.views().values()))


def management_snapshot(directory):
    path=Path(directory)/'transcripts.sqlite3'
    if not path.exists():return dict(revision=0,blocked=set())
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN') # Views, audit and source rows must share one WAL snapshot.
        table=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_views'").fetchone()
        if not table:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_changes'").fetchone():
                raise ValueError('memory_management_incomplete')
            return dict(revision=0,blocked=set())
        policy=object.__new__(MemoryPolicy);policy.db=db
        views=policy.views()
        originals={r['turn_id']:r for r in db.execute('SELECT t.* FROM turns t JOIN memory_views v ON t.turn_id=v.turn_id')}
        for identifier in views:
            row=originals.get(identifier)
            if row is None:raise ValueError('memory_source_missing')
            policy.project(row,views)
        blocked={k for k,v in views.items() if v['action'] in ('exclude','correct')}
        revision=db.execute('SELECT COALESCE(MAX(seq),0) FROM memory_changes').fetchone()[0]
    return dict(revision=revision,blocked=blocked)


def filter_profile_sources(state, directory):
    """Old profile facts remain auditable, but managed sources cannot be reused."""
    blocked=management_snapshot(directory)['blocked']
    result=dict(state)
    result['facts']={k:v for k,v in state['facts'].items() if v.get('turn_id') not in blocked}
    result['managed_sources_omitted']=len(state['facts'])-len(result['facts'])
    return result


def sync_initiative_memory(store, directory):
    revision=management_snapshot(directory)['revision']
    if store.read().get('memory_management_revision',0)!=revision:
        # A strategy may paraphrase removed history even when no structured fact
        # refers to it. Pause it too; ordinary fresh user feedback can replan.
        def update(state):
            state.update(memory_management_revision=revision,next_review_at=None,strategy='',review_hold=True)
        store.change('memory_management_changed',{'memory_revision':revision},update)
