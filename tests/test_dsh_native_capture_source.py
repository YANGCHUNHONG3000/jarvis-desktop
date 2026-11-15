"""Offline capture export: real receipt inspectors and isolated SQLite ledger."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_capture_source as capture
from agent_service import dsh_native_tasks as tasks
from agent_service import dsh_native_agent_desktop as desktop
from agent_service import dsh_native_agent_pause as pause
from agent_service.dsh_native_gateway import encoded
from test_dsh_native_tasks import native, put, inventory
from test_dsh_native_agent_desktop import session, observe, finish, payload, snapshot, refmap, NODE


@pytest.fixture
def historical(session, native, tmp_path, monkeypatch):
    base = tmp_path / 'tasks'
    monkeypatch.setattr(tasks, 'DEFAULT_BASE', base)
    store = tasks.NativeTaskStore(base)
    record = store.prepare(session.task, agent_desktop_scope=session.scope)
    root = Path(record['run_root'])
    actor = desktop.new_session(root, session.scope, session.task)
    path = Path(actor.config['home']) / 'snapshots/snap1/refmap.json'
    put(path, refmap())
    observe(actor)
    put(root / 'profile-input.json', {'workspaceRoot': record['workspace'], 'agentDesktop': actor.configuration()})
    put(root / 'gateway/transport.json', {'schema': 2, 'production': True, 'max_calls': record['max_calls'],
        'max_preflight_attempts': 3, 'shared_ledger': 'existing CloudClient default'})
    call = native.call(root)
    put(root / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False, 'blocked': False,
        'owned_process_tree_closed': True, 'model_calls': 1, 'elapsed_seconds': 1.0})
    put(root.parent / 'execution-claim.json', {'id': record['id'], 'automatic_replay': False,
        'submission_sha256': sha256(encoded(record)).hexdigest()})
    put(root.parent / 'terminal.json', {'status': 'failed', 'error': 'native_task_execution_failed',
        'semantic_goal_success': None, 'artifacts': []})
    put(root / 'gateway/blocked.json', {'reason': 'model_call_failed_no_replay', 'automatic_replay': False})
    return SimpleNamespace(root=root, actor=actor, call=call, record=record,
                           destination=tmp_path / 'new-capture', ledger=tasks.DEFAULT_LEDGER)


def prohibit_execution(monkeypatch):
    monkeypatch.setattr(desktop, '_cli', lambda *a, **k: pytest.fail('native CLI invoked during export'))
    monkeypatch.setattr(desktop, 'discover_windows', lambda *a, **k: pytest.fail('live desktop observation'))
    monkeypatch.setattr(tasks.CloudClient, '__init__', lambda *a, **k: pytest.fail('CloudClient constructed'))
    monkeypatch.setattr(tasks.subprocess, 'Popen', lambda *a, **k: pytest.fail('process started'))


def test_export_and_reinspect_failed_unsealed_source_without_mutation(historical, monkeypatch):
    f = historical
    before = inventory(f.root.parent)
    ledger = (f.ledger.read_bytes(), f.ledger.stat().st_mtime_ns)
    prohibit_execution(monkeypatch)
    result = capture.prepare_capture_source([f.root], f.destination)
    assert capture.inspect_capture_bundle(result['bundle_path']) == result
    assert inventory(f.root.parent) == before
    assert (f.ledger.read_bytes(), f.ledger.stat().st_mtime_ns) == ledger
    assert len(result['artifacts']) == 1 and Path(result['artifacts'][0]['path']).name == 'captures.json'
    assert result['sources'][0]['status'] == 'failed'
    data = json.loads((f.destination / 'captures.json').read_text('utf-8'))
    assert data['continuation_eligibility'] is False and data['semantic_goal_success'] is None
    assert data['menu_contents_verified'] is False and data['foreground_guarantee'] is False
    assert data['sources'][0]['unsealed'] is True
    assert data['sources'][0]['captures'][0]['nodes'][0]['name'] == '副本.xlsx'
    manifest = json.loads((f.destination / 'manifest.json').read_text('utf-8'))
    original = manifest['sources'][0]['inventory']
    assert set(original) == {p.relative_to(f.root.parent).as_posix() for p in f.root.parent.rglob('*') if p.is_file()}
    assert all(set(row) == {'sha256', 'size', 'mtime_ns'} for row in original.values())


def verified_selection(f, monkeypatch):
    args = {'ref_id': '@snap1:e1', 'value': NODE['name']}
    assert f.actor.tool_call(payload('before', 'desktop_select', args, 'select'))['ok']
    node = deepcopy(NODE)
    node['states'] = ['selected']
    monkeypatch.setattr(desktop, '_cli', lambda *a: snapshot(node))
    body = {'ok': True, 'data': {'action': 'select',
        'steps': [{'label': 'SelectionItemPattern.Select', 'outcome': 'succeeded',
                   'mechanism': 'semantic_api', 'verified': True}],
        'disposition': {'delivery': 'delivered_verified', 'retry': 'unsafe'}}}
    assert finish(f.actor, 'desktop_select', args, 'select', body)['verified'] is True


def test_delivered_action_keeps_original_label_and_positive_post_state(historical, monkeypatch):
    f = historical
    verified_selection(f, monkeypatch)
    prohibit_execution(monkeypatch)
    result = capture.prepare_capture_source([f.root], f.destination)
    data = json.loads(Path(result['artifacts'][0]['path']).read_text('utf-8'))
    fact = data['sources'][0]['verified_action_facts'][0]
    assert fact['target']['name'] == NODE['name'] and fact['post_state']['states'] == ['selected']
    assert any(key.endswith('verification.json') for key in fact['proof_files'])


@pytest.mark.parametrize('change', ['missing_response', 'failed_call', 'missing_final', 'unknown', 'pending',
                                  'unclosed', 'timeout', 'running', 'submission', 'config', 'refmap',
                                  'ledger_pending', 'ledger_missing', 'duplicate_paid'])
def test_rejects_incomplete_unknown_or_changed_source_before_creating_output(historical, change, native):
    f = historical
    if change == 'missing_response':
        (f.call / 'response.json').unlink()
    elif change == 'failed_call':
        put(f.call / 'failed.json', {'ledger': None})
    elif change == 'missing_final':
        (f.root / 'tools/s.final.json').unlink()
    elif change == 'unknown':
        value = json.loads((f.root / 'tools/s.final.json').read_text())
        value['unknown'] = True
        put(f.root / 'tools/s.final.json', value)
    elif change == 'pending':
        assert f.actor.tool_call(payload('before', 'desktop_snapshot', {'window_id': 'w-123'}, 'pending'))['ok']
    elif change in {'unclosed', 'timeout'}:
        value = json.loads((f.root / 'supervisor-result.json').read_text())
        value['owned_process_tree_closed' if change == 'unclosed' else 'timed_out'] = change == 'timeout'
        put(f.root / 'supervisor-result.json', value)
    elif change == 'running':
        put(f.root.parent / 'terminal.json', {'status': 'running'})
    elif change == 'submission':
        (f.root.parent / 'task.txt').write_text('changed', encoding='utf-8')
    elif change == 'config':
        value = json.loads((f.root / 'profile-input.json').read_text())
        value['workspaceRoot'] += '-other'
        put(f.root / 'profile-input.json', value)
    elif change == 'refmap':
        value = refmap()
        value['inner']['@e1']['source_window_id'] = 'w-999'
        put(f.root / 'agent-desktop/s/refmap.json', value)
    elif change in {'ledger_pending', 'ledger_missing'}:
        with sqlite3.connect(f.ledger) as db:
            if change == 'ledger_missing':
                db.execute('DELETE FROM reservations')
            else:
                db.execute('UPDATE reservations SET settled_at=NULL, settled_day=NULL, charge_micro=NULL, usage_json=NULL')
    elif change == 'duplicate_paid':
        extra = native.call(f.root, content='another complete request')
        first = json.loads((f.call / 'response.json').read_text())['ledger']
        for path in (extra / 'response.json', extra / 'attempt-01/completed.json'):
            value = json.loads(path.read_text())
            value['ledger'] = first
            put(path, value)
        value = json.loads((f.root / 'supervisor-result.json').read_text())
        value['model_calls'] = 2
        put(f.root / 'supervisor-result.json', value)
    with pytest.raises(ValueError):
        capture.prepare_capture_source([f.root], f.destination)
    assert not f.destination.exists()


@pytest.mark.parametrize('change', ['source_bytes', 'source_mtime', 'extra_source', 'capture', 'manifest', 'extra_bundle'])
def test_inspect_rejects_tampered_bundle_or_any_source_inventory_change(historical, change):
    f = historical
    result = capture.prepare_capture_source([f.root], f.destination)
    if change == 'source_bytes':
        (f.root / 'agent-desktop/s/receipt.json').write_text('{}', encoding='utf-8')
    elif change == 'source_mtime':
        import os
        path = f.root / 'agent-desktop/s/receipt.json'
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10000000))
    elif change == 'extra_source':
        (f.root.parent / 'new.txt').write_bytes(b'extra')
    elif change == 'capture':
        (f.destination / 'captures.json').write_text('{}', encoding='utf-8')
    elif change == 'manifest':
        value = json.loads((f.destination / 'manifest.json').read_text())
        value['sources'][0]['status'] = 'completed'
        put(f.destination / 'manifest.json', value)
    else:
        (f.destination / 'extra.txt').write_bytes(b'extra')
    with pytest.raises(ValueError):
        capture.inspect_capture_bundle(result['bundle_path'])


def test_duplicate_source_and_repeated_export_do_not_replay_or_overwrite(historical):
    f = historical
    with pytest.raises(ValueError, match='duplicate_source'):
        capture.prepare_capture_source([f.root, f.root], f.destination)
    capture.prepare_capture_source([f.root], f.destination)
    before = inventory(f.destination)
    with pytest.raises(ValueError, match='new_independent_destination'):
        capture.prepare_capture_source([f.root], f.destination)
    assert inventory(f.destination) == before


def test_a_repeated_action_in_historical_receipts_cannot_be_exported(historical, monkeypatch):
    f = historical
    verified_selection(f, monkeypatch)
    original = f.root / 'agent-desktop/select'
    duplicate = original.with_name('repeated')
    for path in original.rglob('*'):
        if path.is_file():
            target = duplicate / path.relative_to(original)
            value = json.loads(path.read_text())
            if type(value) is dict and value.get('call_id') == 'select':
                value['call_id'] = 'repeated'
            if path.name == 'order.json':
                value['order'] = 3
            put(target, value)
    for suffix in ('intent', 'result', 'final'):
        value = json.loads((f.root / f'tools/select.{suffix}.json').read_text())
        if suffix == 'intent':
            value['call_id'] = 'repeated'
        put(f.root / f'tools/repeated.{suffix}.json', value)
    prohibit_execution(monkeypatch)
    with pytest.raises(ValueError, match='historical_action_repeated'):
        capture.prepare_capture_source([f.root], f.destination)
    assert not f.destination.exists()


def test_output_cannot_be_placed_inside_source_workspace(historical):
    with pytest.raises(ValueError, match='new_independent_destination'):
        capture.prepare_capture_source([historical.root], Path(historical.record['workspace']) / 'outputs/capture')


def test_projection_preserves_booleans_and_explicit_omissions():
    value = {'name': '原始标签', 'role': 'checkbox', 'checked': False, 'selected': True,
             'states': [], 'children': [{'name': str(index), 'role': 'button'} for index in range(100)]}
    result = capture._tree(value)
    assert result['total_nodes'] == 101 and result['omitted_nodes'] == 101 - capture.MAX_NODES
    assert result['nodes'][0]['checked'] is False and result['nodes'][0]['selected'] is True
    assert result['nodes'][0]['states'] == [] and result['projection_complete'] is False
    assert capture._node({'name': 'x' * 300})['truncated_fields'] == ['name']


@pytest.fixture
def parent_child(historical, native, monkeypatch, tmp_path):
    f = historical
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'pause-claims')
    (f.root / 'gateway/blocked.json').unlink()
    marker = {'schema': 1, 'task_id': f.record['id'], 'run_root': str(f.root),
              'submission_sha256': sha256(encoded(f.record)).hexdigest()}
    put(f.root.parent / 'agent-desktop-pause-request.json', marker)
    gateway = SimpleNamespace(root=f.root / 'gateway', blocked=False, calls=1, _cached=lambda *a: None)
    with pytest.raises(ValueError, match='paused_before_model'):
        pause.capture_pause(gateway, {'messages': [{'role': 'user', 'content': 'same original task'}]})
    assert f.actor.tool_call({'phase': 'final'})['ok'] is True
    put(f.root / 'stdout.jsonl', {})
    (f.root / 'stdout.jsonl').write_text(json.dumps({'type': 'session', 'sessionId': 'native'}) + '\n', encoding='utf-8')
    session_file = f.root / 'home/sessions/native/session.v4.jsonl.zstd'
    session_file.parent.mkdir(parents=True)
    session_file.write_bytes(b'opaque original SDK session proof')
    put(f.root.parent / 'terminal.json', {'status': 'paused', 'error': None})
    store = tasks.NativeTaskStore(f.root.parent.parent)
    child_record = store.prepare_agent_desktop_resume(f.record['id'])
    child = Path(child_record['run_root'])
    pause.materialize_pause(child_record['agent_desktop_resume'], child)
    actor = desktop.new_session(child, f.actor.scope, f.actor.task)
    actor.seed_completed(child_record['agent_desktop_resume']['completed_semantic_keys'])
    put(Path(actor.config['home']) / 'snapshots/snap1/refmap.json', refmap())
    observe(actor)
    put(child / 'profile-input.json', {'workspaceRoot': child_record['workspace'], 'agentDesktop': actor.configuration()})
    put(child / 'gateway/transport.json', {'schema': 2, 'production': True, 'max_calls': child_record['max_calls'],
        'max_preflight_attempts': 3, 'shared_ledger': 'existing CloudClient default'})
    native.call(child, content='independent child paid request')
    put(child / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False, 'blocked': False,
        'owned_process_tree_closed': True, 'model_calls': 1, 'elapsed_seconds': 1.0})
    put(child.parent / 'execution-claim.json', {'id': child_record['id'], 'automatic_replay': False,
        'submission_sha256': sha256(encoded(child_record)).hexdigest()})
    put(child.parent / 'terminal.json', {'status': 'failed', 'error': 'native_task_execution_failed'})
    return f, child, pause._claim_path(f.root)


def test_parent_child_both_inventories_and_external_claim_are_frozen(parent_child, monkeypatch):
    parent, child, claim = parent_child
    before_parent, before_child = inventory(parent.root.parent), inventory(child.parent)
    prohibit_execution(monkeypatch)
    # Parent validation requires only the fixed runtime identity read, never CLI.
    result = capture.prepare_capture_source([parent.root, child], parent.destination)
    manifest = json.loads(Path(result['bundle_path']).read_text('utf-8'))
    sources = {source['run_root']: source for source in manifest['sources']}
    child_source = sources[str(child)]
    assert child_source['status'] == 'failed' and sources[str(parent.root)]['status'] == 'paused'
    assert child_source['dependencies'][0]['root'] == str(parent.root.parent)
    assert child_source['dependencies'][1]['file']['path'] == str(claim)
    assert 'mtime_ns' in child_source['dependencies'][1]['file']
    assert capture.inspect_capture_bundle(result['bundle_path']) == result
    assert inventory(parent.root.parent) == before_parent and inventory(child.parent) == before_child


@pytest.mark.parametrize('change', ['parent_bytes', 'parent_mtime', 'claim_bytes', 'claim_mtime'])
def test_child_capture_rejects_parent_or_external_claim_mutation(parent_child, change):
    parent, child, claim = parent_child
    result = capture.prepare_capture_source([child], parent.destination)
    target = claim if change.startswith('claim') else parent.root / 'stdout.jsonl'
    if change == 'parent_bytes':
        target.write_bytes(b'changed after capture')
    elif change == 'claim_bytes':
        target.write_bytes(b'{}')
    if change.endswith('mtime'):
        import os
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10000000))
    with pytest.raises(ValueError):
        capture.inspect_capture_bundle(result['bundle_path'])


def test_v2_bundle_keeps_exact_original_bytes_and_can_still_back_a_task(historical, monkeypatch):
    f = historical
    # Generate using the original v2 ordering and computer.write_new serializer.
    sources, projection = capture._collect([f.root], projection_version=2)
    f.destination.mkdir()
    put(f.destination / 'captures.json', projection)
    artifact = tasks._artifact(f.destination / 'captures.json')
    put(f.destination / 'manifest.json', {'schema': 1, 'kind': capture.KIND, 'projection_version': 2,
        'sources': sources, 'capture_artifact': artifact})
    before = inventory(f.destination)
    prohibit_execution(monkeypatch)
    result = capture.inspect_capture_bundle(f.destination / 'manifest.json')
    assert result['artifacts'] == [artifact] and inventory(f.destination) == before
    store = tasks.NativeTaskStore(f.root.parent.parent)
    record = store.prepare('只读旧捕获，另写新报告。', source_run=result['bundle_path'], source_kind='verified_capture')
    assert tasks.NativeTaskStore(store.base)._submission(record['id']) == record
    assert inventory(f.destination) == before


def test_new_projection_is_multiline_bounded_and_facts_precede_controls(historical):
    f = historical
    result = capture.prepare_capture_source([f.root], f.destination)
    raw = Path(result['artifacts'][0]['path']).read_bytes()
    projection = json.loads(raw)
    assert projection['projection_version'] == 3
    assert len(encoded(projection)) <= capture.MAX_CAPTURE_BYTES
    assert 1 < len(raw.splitlines()) < 2000
    assert max(len(line.decode('utf-8').encode('utf-16-le')) // 2 for line in raw.splitlines()) < 2000
    assert raw.index(b'"verified_action_facts"') < raw.index(b'"captures"')
    assert capture.inspect_capture_bundle(result['bundle_path']) == result


def sdk_read_oracle(path):
    """Load and execute the installed original SDK's registered read tool."""
    module = Path('data/dsh-native-182/runtime/node_modules/@deepseek-ai/dsh-tool-fs/lib/index.js').resolve()
    if not module.is_file() or not shutil.which('node'):
        pytest.skip('installed original SDK needed for default-read oracle')
    script = r'''
const m = await import(process.argv[1]);
const fs = await import('node:fs/promises');
const file = process.argv[2];
let tool;
const ctx = {
  tools: {register(t) {tool=t;}},
  systemPrompt: {section() {}, getSectionOrder() {return 0;}},
  fs: {
    async resolve(path) {return {displayPath:path};},
    async stat(t) {return {type:'file',size:(await fs.stat(t.displayPath)).size,version:'oracle-read'};},
    async readText(t) {return fs.readFile(t.displayPath,'utf8');},
    processPath(t) {return t.displayPath;}
  },
  emit() {}
};
const config = m.Config({read:true,readImage:false,write:false,edit:false,applyPatch:false});
m.apply(ctx,config);
const args={file_path:file}; // Deliberately no offset, limit, or custom caps.
const value=await tool.execute(args,{});
const rendered=tool.output.render(args,value);
process.stdout.write(JSON.stringify({config,value,rendered}));
'''
    result = subprocess.run(['node', '--input-type=module', '-e', script, module.as_uri(), str(path)],
                            capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_original_sdk_default_read_gets_all_three_real_captured_action_facts(tmp_path):
    runs = [Path('data/dsh-tasks') / task / 'run' for task in
            ('8638a81d472a4fea89dbe71313abcf21', '01e2e422359d4b2792f08bd3b3e55dea')]
    if any(not path.is_dir() for path in runs):
        pytest.skip('original protected local captures needed for integration oracle')
    before = {str(path): inventory(path.parent) for path in runs}
    _, projection = capture._collect(runs)
    path = tmp_path / 'captures-v3.json'
    path.write_bytes(capture._capture_bytes(projection, 3))
    oracle = sdk_read_oracle(path)
    assert oracle['config']['readMaxLineLength'] == 2000 and oracle['config']['readLimit'] == 2000
    assert oracle['config']['readMaxBytes'] == 51200
    value = oracle['value']
    assert len(value['lines']) == value['totalLines']
    assert not any('line truncated' in line['text'] for line in value['lines'])
    read_back = json.loads('\n'.join(line['text'] for line in value['lines']))
    assert read_back == projection
    facts = [fact for source in read_back['sources'] for fact in source['verified_action_facts']]
    assert sorted(fact['tool'] for fact in facts) == ['desktop_check', 'desktop_select', 'desktop_uncheck']
    assert all(fact['verified'] is True for fact in facts)
    assert 'End of file' in oracle['rendered'][0]['text'] and 'Output capped' not in oracle['rendered'][0]['text']
    # The unchanged v2 source demonstrates the original native per-line failure.
    _, previous = capture._collect(runs, projection_version=2)
    old_path = tmp_path / 'captures-v2.json'
    old_path.write_bytes(capture._capture_bytes(previous, 2))
    old = sdk_read_oracle(old_path)
    assert any('line truncated to 2000 chars' in line['text'] for line in old['value']['lines'])
    assert {str(path): inventory(path.parent) for path in runs} == before
