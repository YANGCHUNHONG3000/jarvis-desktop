import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_resume as resume


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def source(tmp_path, monkeypatch):
    source, workspace = tmp_path / 'parent', tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'done.txt').write_text('complete', encoding='utf-8')
    put(source / 'profile-input.json', {'profile': 'headless', 'model': resume.MODEL,
                                      'workspaceRoot': str(workspace)})
    put(source / 'supervisor-result.json', {'exit_code': 1, 'timed_out': False,
                                          'owned_process_tree_closed': True})
    put(source / 'stdout.jsonl', {'type': 'session', 'sessionId': 'session-example'})
    put(source / 'tools/write.intent.json', {'name': 'write', 'session_id': 'session-example',
        'arguments': {'file_path': 'done.txt', 'content': 'complete'}})
    for suffix in ('result', 'final'):
        put(source / f'tools/write.{suffix}.json', {'unknown': False, 'result': {'isError': False}})
    put(source / 'gateway/call-a/response.json', {'ledger': {'state': 'settled'}})
    put(source / 'gateway/transport.json', {'max_calls': 20})
    log = source / 'home/sessions/workspace/session-example/session.v4.jsonl.zstd'
    log.parent.mkdir(parents=True)
    log.write_bytes(b'opaque-original-session')
    monkeypatch.setattr(resume, 'inspect_recovery_source', lambda _root: {
        'production': True, 'request_sha256': 'proved-preflight-request', 'completed_calls': 1,
        'request': {'messages': [{'role': 'user', 'content': 'original task'}]}})
    monkeypatch.setattr(resume, 'CloudClient', lambda: SimpleNamespace(last_call=None))
    monkeypatch.setattr(resume, 'ledger_proof', lambda client: None)
    monkeypatch.setattr(resume, 'CLAIMS', tmp_path / 'claims')
    return source


def inventory(source):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in source.rglob('*') if p.is_file()}


@pytest.mark.skipif(resume.os.name != 'nt', reason='Real Windows ordinary path-length regression')
def test_long_native_session_chooses_short_child_before_claim_and_copies_original(source):
    old = next((source / 'home/sessions').rglob('*.zstd'))
    base = source / 'home/sessions'
    tail = Path('session-example/session.v4.jsonl.zstd')
    padding = 'w' * (253-len(str(base / 'x' / tail))+1)
    original = base / padding / tail
    original.parent.mkdir(parents=True)
    old.rename(original)
    assert len(str(original)) == 253
    before = inventory(source)
    proof = resume.inspect_resume_source(source)
    normal = source.with_name(source.name+'-readonly')
    assert max(len(str(normal/p)) for p in proof['session_files']) >= 260
    destination = resume.continuation_destination(proof)
    assert destination == source.with_name('r')
    with pytest.raises(ValueError, match='destination_path_limit'):
        resume.materialize_resume(proof, normal)
    assert not resume.CLAIMS.exists()
    resume.materialize_resume(proof, destination)
    assert inventory(source) == before
    assert (destination/proof['session_files'][0]).read_bytes() == original.read_bytes()


def test_native_log_cloned_without_rewriting_parent_and_single_claim(source, tmp_path):
    before = inventory(source)
    proof = resume.inspect_resume_source(source)
    child = tmp_path / 'child'
    resume.materialize_resume(proof, child)
    assert inventory(source) == before
    assert proof['scope'] == 'read_only'
    relative = proof['session_files'][0]
    assert (child / relative).read_bytes() == (source / relative).read_bytes()
    assert json.loads((child / 'continuation.json').read_text('utf-8'))['source'] == str(source)
    with pytest.raises(FileExistsError):
        resume.materialize_resume(proof, tmp_path / 'another-child')


@pytest.mark.parametrize('change', ['unknown', 'missing_final', 'artifact', 'chain', 'session', 'edit', 'timeout'])
def test_source_not_silently_accepted(source, change):
    if change == 'unknown':
        put(source / 'tools/blocked.json', {'reason': 'unknown'})
    elif change == 'missing_final':
        (source / 'tools/write.final.json').rename(source / 'tools/write.final.saved')
    elif change == 'artifact':
        (source.parent / 'workspace/done.txt').write_text('changed', encoding='utf-8')
    elif change == 'chain':
        put(source / 'continuation.json', {'scope': 'read_only'})
    elif change == 'session':
        put(source / 'stdout.jsonl', {'type': 'session', 'sessionId': 'session-wrong'})
    elif change == 'edit':
        p = source / 'tools/write.intent.json'
        d = json.loads(p.read_text('utf-8'));d['name'] = 'edit';put(p, d)
    elif change == 'timeout':
        put(source / 'supervisor-result.json', {'exit_code': 1, 'timed_out': True, 'owned_process_tree_closed': True})
    with pytest.raises((ValueError, OSError)):
        resume.inspect_resume_source(source)


def test_change_between_inspection_and_claim_is_refused(source, tmp_path):
    proof = resume.inspect_resume_source(source)
    put(source / 'tools/new-unknown.intent.json', {'name': 'write'})
    with pytest.raises((ValueError, OSError)):
        resume.materialize_resume(proof, tmp_path / 'child')
    assert not (tmp_path / 'child/continuation.json').exists()


def test_ledger_failure_blocks_before_copy(source, monkeypatch):
    def reject(_client):
        raise ValueError('ledger mismatch')
    monkeypatch.setattr(resume, 'ledger_proof', reject)
    with pytest.raises(ValueError, match='ledger mismatch'):
        resume.inspect_resume_source(source)


def test_resume_budget_is_at_most_three_and_within_parent_remainder(source):
    assert resume.inspect_resume_source(source)['max_calls'] == 3
    put(source / 'gateway/transport.json', {'max_calls': 4})
    assert resume.inspect_resume_source(source)['max_calls'] == 2
    put(source / 'gateway/transport.json', {'max_calls': 2})
    with pytest.raises(ValueError, match='budget_exhausted'):
        resume.inspect_resume_source(source)


def test_explicit_launcher_resume_obeys_budget_and_history_gate(source, tmp_path, monkeypatch):
    from argparse import Namespace
    import run_jarvis_native_dsh as launcher
    runtime = tmp_path / 'runtime'
    cli = runtime / 'node_modules/@deepseek-ai/dsh/lib/bin.js'
    cli.parent.mkdir(parents=True)
    cli.write_text('// not executed', encoding='utf-8')
    def gateway(root, **kwargs):
        assert kwargs['max_calls'] == 3
        assert kwargs['expected_history'] == [{'role': 'user', 'content': 'original task'}]
        raise RuntimeError('verified_boundary_before_any_dispatch')
    monkeypatch.setattr(launcher, 'NativeGateway', gateway)
    with pytest.raises(RuntimeError, match='verified_boundary'):
        launcher.run(Namespace(workspace=source.parent / 'workspace', run_root=tmp_path / 'child',
            runtime=runtime, task_file=None, resume_from=source, profile='headless',
            browser_host=[], windows_scope=None, edge=None, max_calls=20, dump_config=False, seconds=60))
