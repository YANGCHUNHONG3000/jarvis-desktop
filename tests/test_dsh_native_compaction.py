from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service.dsh_native_compaction import POLICY, prune, resume_prefix
from agent_service.dsh_native_gateway import NativeGateway
from agent_service.openai_profile import MODEL
from test_dsh_native_gateway import Client
from test_dsh_native_tasks import native, put
from agent_service import dsh_native_tasks as tasks


def history(name='mcp__agent-desktop__desktop_snapshot'):
    return [{'role': 'user', 'content': '只操作获批窗口'},
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'snapshot-original', 'type': 'function', 'function': {'name': name, 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'snapshot-original', 'content': '汉字😀' * 4000}]


def current(original, compact=True):
    result = deepcopy(original)
    if compact:
        result[-1]['content'] = prune(result[-1]['content'])
    return result + [{'role': 'user', 'content': '继续剩余步骤'}]


def test_exact_codepoint_projection_matches_installed_official_pruner(tmp_path):
    module = Path('data/dsh-native-182/runtime/node_modules/@deepseek-ai/dsh-compaction-tool-result-pruner/lib/index.js').resolve()
    if not module.is_file() or not shutil.which('node'):
        pytest.skip('installed original SDK needed for oracle')
    texts = ['a' * 8192, 'a' * 8193, '汉字😀' * 4000]
    fixture = tmp_path / 'samples.json'
    fixture.write_text(json.dumps(texts), encoding='utf-8')
    script = ("const m=await import(process.argv[1]);const fs=await import('node:fs');"
              "const p=Object.create(m.ToolResultPruner.prototype);p.config=m.resolveConfig();"
              "process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(process.argv[2],'utf8'))"
              ".map(s=>p.pruneContent([{type:'text',text:s}]))));")
    result = subprocess.run(['node', '--input-type=module', '-e', script, module.as_uri(), str(fixture)],
                            capture_output=True, text=True, encoding='utf-8', timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [None if prune(s) is None else [{'type': 'text', 'text': prune(s)}] for s in texts]


@pytest.mark.parametrize('name', ['read', 'glob', 'grep', 'mcp__agent-desktop__desktop_snapshot',
                                  'mcp__agent-desktop__desktop_get', 'mcp__agent-desktop__desktop_is'])
def test_only_exact_bound_read_result_projection_is_accepted(name):
    old = history(name)
    assert not resume_prefix(current(old), old)
    assert resume_prefix(current(old), old, allow_prune=True)
    assert resume_prefix(current(old, False), old, allow_prune=True)


@pytest.mark.parametrize('damage', ['head', 'tail', 'marker', 'id', 'role', 'user', 'arguments', 'extra', 'short', 'unbound', 'duplicate'])
def test_pruned_history_keeps_all_identity_and_exact_original_text(damage):
    old = history(); new = current(old)
    if damage == 'head': new[2]['content'] = 'X' + new[2]['content'][1:]
    elif damage == 'tail': new[2]['content'] += 'X'
    elif damage == 'marker': new[2]['content'] = new[2]['content'].replace('middle pruned', 'approved')
    elif damage == 'id': new[2]['tool_call_id'] = 'different'
    elif damage == 'role': new[2]['role'] = 'user'
    elif damage == 'user': new[0]['content'] += 'change'
    elif damage == 'arguments': new[1]['tool_calls'][0]['function']['arguments'] = '{"x":1}'
    elif damage == 'extra': new[2]['unknown'] = False
    elif damage == 'short': old[2]['content'] = 'not over threshold'
    elif damage == 'unbound': old[1]['tool_calls'][0]['id'] = 'other'
    elif damage == 'duplicate': old[1]['tool_calls'] *= 2; new[1]['tool_calls'] *= 2
    assert not resume_prefix(new, old, allow_prune=True)


@pytest.mark.parametrize('name', ['mcp__agent-desktop__desktop_select', 'mcp__agent-desktop__desktop_check',
                                  'mcp__agent-desktop__desktop_uncheck', 'write', 'todo_write', 'unknown'])
def test_action_results_never_pruned(name):
    old = history(name)
    assert not resume_prefix(current(old), old, allow_prune=True)


def test_first_gateway_request_stays_exact_then_verified_read_projection_is_admitted(tmp_path):
    client=Client();old=history()
    gateway=NativeGateway(tmp_path/'gateway',client_factory=lambda:client,agent_desktop=object(),expected_history=old)
    body={'model':MODEL,'messages':current(old),'tools':[]}
    with pytest.raises(ValueError,match='resume_history_changed'):gateway.complete(body)
    assert client.count == 0 and not list(gateway.root.glob('call-*'))
    gateway.complete({**body,'messages':current(old,False)})
    gateway.complete({**body,'messages':current(old)+[{'role':'assistant','content':'继续只读整理'}]})
    assert client.count == 2
    assert json.loads((gateway.root/'transport.json').read_text())['resume_compaction'] == POLICY


def test_other_gateway_profiles_keep_exact_history(tmp_path):
    old=history();client=Client()
    gateway=NativeGateway(tmp_path/'gateway',client_factory=lambda:client,expected_history=old)
    gateway.complete({'model':MODEL,'messages':current(old,False),'tools':[]})
    with pytest.raises(ValueError,match='resume_history_changed'):
        gateway.complete({'model':MODEL,'messages':current(old),'tools':[]})
    assert client.count == 1


def test_final_inspector_uses_same_projection_with_real_isolated_sqlite(native,tmp_path):
    root=tmp_path/'new-run';old=history()
    put(root/'gateway/transport.json',{'schema':2,'production':True,'shared_ledger':'existing CloudClient default',
                                     'resume_compaction':POLICY})
    native.call(root,messages=current(old,False),started_at=1.0)
    native.call(root,messages=current(old)+[{'role':'assistant','content':'继续只读整理'}],started_at=2.0)
    result=tasks._calls(root,{'model_calls':2},expected_history=old,allow_native_compaction=True)
    assert result['paid_calls'] == 2 and result['total_tokens'] == 10
    with pytest.raises(ValueError,match='history_changed'):
        tasks._calls(root,{'model_calls':2},expected_history=old)


@pytest.mark.parametrize('compact',[False,True])
def test_settled_resume_user_identity_cannot_change(tmp_path,compact):
    old=history();client=Client()
    gateway=NativeGateway(tmp_path/'gateway',client_factory=lambda:client,agent_desktop=object(),expected_history=old)
    gateway.complete({'model':MODEL,'messages':current(old,False),'tools':[]})
    new=current(old,compact);new[-1]['content']='a different followup'
    with pytest.raises(ValueError,match='history_changed'):
        gateway.complete({'model':MODEL,'messages':new,'tools':[]})
    assert client.count == 1


def test_first_native_resume_rejects_extra_messages_before_client(tmp_path):
    old=history();client=Client()
    gateway=NativeGateway(tmp_path/'gateway',client_factory=lambda:client,agent_desktop=object(),expected_history=old)
    with pytest.raises(ValueError,match='history_changed'):
        gateway.complete({'model':MODEL,'messages':current(old,False)+[{'role':'assistant','content':'unexpected'}],'tools':[]})
    assert client.count == 0 and not list(gateway.root.glob('call-*'))


def test_historical_pruned_request_cannot_precede_exact_first_call(native,tmp_path):
    root=tmp_path/'new-run';old=history()
    put(root/'gateway/transport.json',{'schema':2,'production':True,'shared_ledger':'existing CloudClient default',
                                     'resume_compaction':POLICY})
    native.call(root,messages=current(old,False),started_at=2.0)
    native.call(root,messages=current(old)+[{'role':'assistant','content':'继续只读整理'}],started_at=1.0)
    with pytest.raises(ValueError,match='first_request_order_invalid'):
        tasks._calls(root,{'model_calls':2},expected_history=old,allow_native_compaction=True)
