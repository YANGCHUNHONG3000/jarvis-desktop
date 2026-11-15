"""Main-GUI callback contracts without starting Tk, models or Office."""
import ast
from pathlib import Path
from types import SimpleNamespace
import pytest
from agent_service import workspace_state


def callback(monkeypatch, *, busy=False, save=True):
    tree=ast.parse(Path('run_jarvis_assistant.py').read_text('utf8'))
    main=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='main')
    fn=next(n for n in main.body if isinstance(n,ast.FunctionDef) and n.name=='accept_openmaus_artifacts')
    calls=[]
    def verify(payload, base):
        calls.append(('verify',payload));return {'payload':payload,'refs':[],'source_ref':None}
    monkeypatch.setattr(workspace_state,'verify',verify)
    ns={'active':{'kind':'busy' if busy else None},'source_choice':{'pending':False},
        'goal_panel':SimpleNamespace(running=False),'TASK_ROOT':Path('fixture'),
        'task_text':SimpleNamespace(get=lambda *_:'用户刚写的新草稿，不能清空'),
        'apply_workspace':lambda value: calls.append(('apply',value)) or True,
        'tabs':SimpleNamespace(select=lambda *_:None),'task_tab':object(),
        'task_status':SimpleNamespace(set=lambda value:calls.append(('status',value))),
        'workspace':SimpleNamespace(save=lambda: calls.append(('save',)) or save)}
    exec(compile(ast.Module(body=[fn],type_ignores=[]),'gui-callback','exec'),ns)
    return ns['accept_openmaus_artifacts'],calls


def test_handoff_preserves_current_draft_and_saves(monkeypatch):
    fn,calls=callback(monkeypatch);records=[{'path':'test.docx','sha256':'a'*64}]
    fn(records)
    payload=calls[0][1]
    assert payload=={'draft':'用户刚写的新草稿，不能清空','records':records,'source':None}
    assert [c[0] for c in calls]==['verify','apply','status','save']


def test_failed_save_is_not_reported_as_success(monkeypatch):
    fn,calls=callback(monkeypatch,save=False)
    with pytest.raises(ValueError,match='openmaus_workspace_save_failed'):fn([])
    assert calls[0][1]['draft']=='用户刚写的新草稿，不能清空'


def test_busy_main_refuses_before_replacing_sources(monkeypatch):
    fn,calls=callback(monkeypatch,busy=True)
    with pytest.raises(ValueError,match='openmaus_main_busy'):fn([])
    assert calls==[]
