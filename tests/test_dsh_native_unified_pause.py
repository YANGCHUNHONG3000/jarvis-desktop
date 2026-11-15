import json
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_unified_pause as pause
from agent_service.dsh_native_gateway import encoded


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded(value))


def boundary(tmp_path, monkeypatch):
    root = tmp_path / 'parent' / 'run'
    gateway_root = root / 'gateway'
    gateway_root.mkdir(parents=True)
    (root / 'tools').mkdir()
    save(root / 'profile-input.json', {'workspaceRoot': str(tmp_path / 'workspace')})
    save(root / 'unified-binding.json', {'approval': 'test'})
    save(root.parent / 'unified-pause-request.json', {'id': 'parent'})
    seals = []
    unified = SimpleNamespace(is_pause_requested=lambda: True, seal=lambda: seals.append(True))
    gateway = SimpleNamespace(root=gateway_root, unified=unified, blocked=False, calls=0)
    from agent_service import dsh_native_tasks
    monkeypatch.setattr(dsh_native_tasks, '_tools', lambda *a, **kw: ([], set()))
    return root, gateway, seals


def test_pause_before_any_model_allocation(tmp_path, monkeypatch):
    root, gateway, seals = boundary(tmp_path, monkeypatch)
    request = {'messages': [{'role': 'user', 'content': 'remaining only'}]}
    with pytest.raises(ValueError, match='unified_paused_before_model'):
        pause.capture_pause(gateway, request)
    saved = pause._read(root / 'unified-pause.json')
    assert saved['request_sha256'] == sha256(encoded(request)).hexdigest()
    assert saved['automatic_replay'] is False and saved['completed_calls'] == 0
    assert seals == [True]
    assert list(gateway.root.iterdir()) == []


def test_unsealed_external_effect_cannot_pause_or_resume(tmp_path, monkeypatch):
    root, gateway, _ = boundary(tmp_path, monkeypatch)
    from agent_service import dsh_native_tasks
    def unknown(*a, **kw):
        raise ValueError('unknown_no_replay')
    monkeypatch.setattr(dsh_native_tasks, '_tools', unknown)
    with pytest.raises(ValueError, match='unknown_no_replay'):
        pause.capture_pause(gateway, {'messages': []})
    assert not (root / 'unified-pause.json').exists()


def test_unsettled_call_cannot_pause(tmp_path, monkeypatch):
    root, gateway, _ = boundary(tmp_path, monkeypatch)
    (gateway.root / 'call-pending').mkdir()
    def cached(*a):
        raise ValueError('pending_unknown')
    gateway._cached = cached
    with pytest.raises(ValueError, match='pending_unknown'):
        pause.capture_pause(gateway, {'messages': []})
    assert not (root / 'unified-pause.json').exists()


def test_resume_prompt_does_not_reobserve_completed_windows(tmp_path):
    text = pause.resume_prompt('edit remaining Excel', tmp_path, tmp_path / 'outputs' / 'child')
    assert '只剩文件核对时不要重新观察桌面' in text
    assert '未知作用不能重试' in text and 'outputs/child' in text


def test_single_child_claim_never_overwrites(tmp_path, monkeypatch):
    source = tmp_path / ('a' * 32) / 'run'
    source.mkdir(parents=True)
    workspace = source.parent / 'workspace'
    (workspace / 'outputs').mkdir(parents=True)
    proof = {'source': str(source), 'workspace': str(workspace), 'request_sha256': 'fixed'}
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(pause, 'verify_pause_proof', lambda proof: proof)
    child = tmp_path / ('b' * 32)
    first = pause.register_resume(proof, child)
    claim = pause._read(pause._claim_path(source))
    with pytest.raises(FileExistsError):
        pause.register_resume(proof, tmp_path / ('c' * 32))
    assert pause._read(pause._claim_path(source)) == claim
    assert first.is_dir()


def test_resume_record_binds_shared_executor_and_prompt(tmp_path, monkeypatch):
    source = tmp_path / ('a' * 32) / 'run'
    child = tmp_path / ('b' * 32)
    child.mkdir()
    scope = {'task': 'original'}
    proof = {'source': str(source), 'workspace': str(tmp_path / 'workspace'), 'scope': scope,
             'artifacts': [], 'request_sha256': 'fixed', 'executor_task_root': str(source.parent),
             'original_executor_prompt': 'approved full prompt', 'max_calls': 7, 'seconds': 90}
    writable = Path(proof['workspace']) / 'outputs' / ('continuation-' + child.name)
    monkeypatch.setattr(pause, 'CLAIMS', tmp_path / 'claims')
    monkeypatch.setattr(pause, 'verify_pause_proof', lambda proof: proof)
    save(pause._claim_path(source), pause._claim(proof, child))
    (child / 'task.txt').write_bytes(pause.resume_prompt('original', proof['workspace'], writable).encode('utf-8'))
    record = {'id': child.name, 'task': 'original', 'unified_scope': scope, 'unified_resume': proof,
              'workspace': proof['workspace'], 'inputs': [], 'source_run': str(source), 'source_kind': 'unified_pause',
              'source_artifacts': [], 'unified_writable_root': str(writable), 'executor_task_root': proof['executor_task_root'],
              'original_executor_prompt': proof['original_executor_prompt'], 'max_calls': 7, 'seconds': 90}
    assert pause.validate_resume_record(record, child) == proof
    record['original_executor_prompt'] = 'broader instruction'
    with pytest.raises(ValueError, match='binding_changed'):
        pause.validate_resume_record(record, child)
