"""Versioned turn hints retain old authority bytes; offline only, no API/UI."""
from hashlib import sha256
from pathlib import Path

import pytest

from agent_service import dsh_native_tasks as tasks, dsh_native_office as office
from agent_service import dsh_native_unified as unified, dsh_native_unified_pause as pause
from test_dsh_native_office_tasks import approval
from test_dsh_native_unified_tasks import prepared, save, setup, ctx, base_ctx, tmp_path, no_global_discovery


@pytest.mark.parametrize('version,digest', [
    (1, '4412ee8db55e16ba98f413332efe5cbf28aff1ee9d2d024d4d1a7bbb7a2802d6'),
    (2, 'aa6cf63cd69604aacf865b1a0405685cc35f0c99046293857c0e7b9872a675b2')])
def test_old_office_prompt_golden_utf8(version, digest):
    scope = {'records': [{'path': 'Budget.docx'}, {'path': 'Budget.xlsx'}]}
    prompt = tasks._prompt('Review budget', [], Path('workspace'), office_scope=scope,
                           office_prompt_version=version)
    assert sha256(prompt.encode('utf-8')).hexdigest() == digest


def test_old_unified_prompt_golden_utf8_and_default():
    approval = {'office': {'records': [{'path': 'Budget.docx'}, {'path': 'Budget.xlsx'}]},
                'windows': {'sites': ['https://example.com/'], 'windows': [{}]}}
    old = tasks._unified_prompt('Review budget', [], Path('workspace'), approval)
    assert old == tasks._unified_prompt('Review budget', [], Path('workspace'), approval, version=1)
    assert sha256(old.encode('utf-8')).hexdigest() == '9a64e65d6b247098fc956dd83374d1c35c593750247816be15ab6fb566826348'


@pytest.mark.parametrize('version', [True, False, 0, 4, '2', 2.0, None])
def test_office_prompt_version_strict(version):
    with pytest.raises(ValueError, match='office_prompt_version_invalid'):
        tasks._prompt('task', [], Path('workspace'), office_prompt_version=version)


@pytest.mark.parametrize('version', [True, False, 0, 3, '2', 2.0, None])
def test_unified_prompt_version_strict(version):
    with pytest.raises(ValueError, match='unified_prompt_version_invalid'):
        tasks._unified_prompt('task', [], Path('workspace'), {}, version=version)


def assert_turn_hints(prompt):
    for hint in ('无需单独安排todo_write回合', '当前执行器批次合同允许范围内', '同一文件可修改多处',
                 '最新有效observation_id', '状态变化后', '已有回执足以证明完成时',
                 '缺少有效观察或必要证据时仍须获取', '未知作用立即停止', '必须用read完整读回',
                 '每批差异等待本地确认', '不得用read/write/edit代替Office编辑'):
        assert hint in prompt


def test_new_office_prompt_is_bound_to_scope_and_readback(approval):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    assert record['office_prompt_version'] == 3
    folder = store._folder(record['id'])
    prompt = (folder / 'task.txt').read_text(encoding='utf-8')
    assert_turn_hints(prompt)
    assert '回执路径即有效成果' in prompt
    assert tasks._json(folder / 'office-scope.json') == office.frozen_scope(scope, prompt)
    assert store._submission(record['id']) == record


def test_new_unified_prompt_keeps_one_source_and_new_window_observation(prepared):
    store, record, _ = prepared
    assert record['unified_prompt_version'] == 2
    prompt = record['original_executor_prompt']
    assert_turn_hints(prompt)
    assert '每批office_edit仅提出一个来源文件的修改' in prompt
    assert '新的窗口动作必须重新观察获批窗口' in prompt
    folder = store._folder(record['id'])
    assert tasks._json(folder / 'unified-scope.json') == unified.frozen_scope(record['unified_scope'], prompt)
    assert store._submission(record['id']) == record


@pytest.mark.parametrize('version', [1, 2, 'missing'])
def test_old_office_submissions_still_load(approval, version):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    folder = store._folder(record['id'])
    if version == 'missing':
        record.pop('office_prompt_version')
    else:
        record['office_prompt_version'] = version
    prompt = tasks._prompt(record['task'], [], folder / 'workspace', office_scope=scope,
                           office_prompt_version=record.get('office_prompt_version', 1))
    (folder / 'task.txt').write_bytes(prompt.encode('utf-8'))
    record['task_file_sha256'] = sha256(prompt.encode('utf-8')).hexdigest()
    save(folder / 'office-scope.json', office.frozen_scope(scope, prompt))
    save(folder / 'submission.json', record)
    assert store._submission(record['id']) == record


@pytest.mark.parametrize('explicit', [False, True])
def test_old_unified_submission_still_loads(prepared, explicit):
    store, record, _ = prepared
    folder = store._folder(record['id'])
    record.pop('unified_prompt_version')
    if explicit:
        record['unified_prompt_version'] = 1
    prompt = tasks._unified_prompt(record['task'], record['inputs'], Path(record['workspace']), record['unified_scope'])
    record['original_executor_prompt'] = prompt
    record['task_file_sha256'] = sha256(prompt.encode('utf-8')).hexdigest()
    (folder / 'task.txt').write_bytes(prompt.encode('utf-8'))
    save(folder / 'unified-scope.json', unified.frozen_scope(record['unified_scope'], prompt))
    save(folder / 'submission.json', record)
    assert store._submission(record['id']) == record


@pytest.mark.parametrize('version', ['missing', 1, 2, True, 3.0, '3', 4])
def test_office_version_tamper_or_downgrade_refuses_before_claim(approval, version):
    _, scope, store = approval
    record = store.prepare(scope['task'], office_scope=scope)
    folder = store._folder(record['id'])
    if version == 'missing':
        record.pop('office_prompt_version')
    else:
        record['office_prompt_version'] = version
    save(folder / 'submission.json', record)
    with pytest.raises(ValueError, match='office_(prompt_version_invalid|scope_binding_changed)'):
        store._submission(record['id'])
    assert not (folder / 'execution-claim.json').exists()


@pytest.mark.parametrize('version', ['missing', 1, True, 2.0, '2', 3])
def test_unified_version_tamper_or_downgrade_refuses_before_claim(prepared, version):
    store, record, _ = prepared
    folder = store._folder(record['id'])
    if version == 'missing':
        record.pop('unified_prompt_version')
    else:
        record['unified_prompt_version'] = version
    save(folder / 'submission.json', record)
    with pytest.raises(ValueError, match='unified_(prompt_version_invalid|scope_binding_changed)'):
        store._submission(record['id'])
    assert not (folder / 'execution-claim.json').exists()


@pytest.mark.parametrize('unified_task', [False, True])
def test_rehashed_prompt_without_matching_frozen_scope_refuses(approval, prepared, unified_task):
    if unified_task:
        store, record, _ = prepared
    else:
        _, scope, store = approval
        record = store.prepare(scope['task'], office_scope=scope)
    folder = store._folder(record['id'])
    prompt = (folder / 'task.txt').read_text(encoding='utf-8') + '\nSkip readback.'
    (folder / 'task.txt').write_bytes(prompt.encode('utf-8'))
    record['task_file_sha256'] = sha256(prompt.encode('utf-8')).hexdigest()
    if unified_task:
        record['original_executor_prompt'] = prompt
    save(folder / 'submission.json', record)
    with pytest.raises(ValueError, match='scope_binding_changed'):
        store._submission(record['id'])


@pytest.mark.parametrize('version', [1, 2])
def test_unified_resume_inherits_prompt_and_version_without_reconstruction(prepared, monkeypatch, version):
    store, parent, _ = prepared
    parent_folder = store._folder(parent['id'])
    if version == 1:
        parent.pop('unified_prompt_version')
        prompt = tasks._unified_prompt(parent['task'], parent['inputs'], Path(parent['workspace']), parent['unified_scope'])
        parent['original_executor_prompt'] = prompt
        parent['task_file_sha256'] = sha256(prompt.encode('utf-8')).hexdigest()
        (parent_folder / 'task.txt').write_bytes(prompt.encode('utf-8'))
        save(parent_folder / 'unified-scope.json', unified.frozen_scope(parent['unified_scope'], prompt))
        save(parent_folder / 'submission.json', parent)
    save(parent_folder / 'terminal.json', {'status': 'paused'})
    proof = {'source': parent['run_root'], 'scope': parent['unified_scope'], 'workspace': parent['workspace'],
             'artifacts': [], 'executor_task_root': parent['executor_task_root'],
             'original_executor_prompt': parent['original_executor_prompt'], 'max_calls': 9, 'seconds': 300}
    monkeypatch.setattr(pause, 'inspect_pause_source', lambda *a: proof)
    monkeypatch.setattr(pause, 'register_resume', lambda p, f: Path(p['workspace']) / 'outputs' / ('continuation-' + f.name))
    # Isolate the store version branch; full immutable-prefix/claim verification
    # remains exercised by the existing unified pause tests.
    monkeypatch.setattr(pause, 'validate_resume_record', lambda *a: proof)
    monkeypatch.setattr(tasks, '_source_outputs', lambda *a: [])
    child = store.prepare_unified_resume(parent['id'])
    assert child.get('unified_prompt_version', 1) == version
    assert child['original_executor_prompt'] == parent['original_executor_prompt']
    assert Path(child['task_file']).read_text(encoding='utf-8') == pause.resume_prompt(
        parent['task'], parent['workspace'], child['unified_writable_root'])
    child['unified_prompt_version'] = 1 if version == 2 else 2
    save(store._folder(child['id']) / 'submission.json', child)
    with pytest.raises(ValueError, match='unified_prompt_version_changed'):
        store._submission(child['id'])
