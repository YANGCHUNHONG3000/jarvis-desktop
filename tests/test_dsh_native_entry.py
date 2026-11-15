"""Main-route integration without UI dispatch, provider access or legacy replay."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service.dsh_native_entry import LEGACY_MODE, NATIVE_MODE, main_inputs


@pytest.mark.parametrize('state,batch', [({'pending': True}, False), ({'auto_required': True}, False),
    ({'retry_ref': {'token': 'old'}}, False), ({'retry_changed': True}, False),
    ({'artifact_ref': {'sha256': 'original'}}, False), ({'mail_export_source': True}, False), ({}, True)])
def test_provenance_cannot_be_downgraded_to_plain_input(state, batch):
    with pytest.raises(ValueError):
        main_inputs(state, 'apparently-plain.csv', batch=batch)


@pytest.mark.parametrize('path', ['old.docx', 'old.xlsx', 'old.xlsm', 'old.exe'])
def test_unsupported_sources_are_not_silently_ignored(path):
    with pytest.raises(ValueError):
        main_inputs({}, path)


def test_explicit_source_replaces_old_and_no_source_choice_is_distinct():
    assert main_inputs({}, 'table.CSV') == [Path('table.CSV')]
    assert main_inputs({}, '', carry=False) == []
    assert main_inputs({}, '', carry=True) is None


class Value:
    def __init__(self, value): self.value = value
    def get(self, *args): return self.value
    def set(self, value): self.value = value


def load_main_functions(env, *names):
    path = Path(__file__).parents[1] / 'run_jarvis_assistant.py'
    main = next(n for n in ast.parse(path.read_text(encoding='utf-8')).body
                if isinstance(n, ast.FunctionDef) and n.name == 'main')
    nodes = [n for n in main.body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(nodes) == len(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), env)


@pytest.fixture
def entry():
    ticket = {'revision': 1, 'text': 'Read prior JSON and write a checklist.'}
    calls = []
    env = dict(active={'kind': None}, execution_mode=Value(NATIVE_MODE),
               native_carry=Value(True), task_draft=SimpleNamespace(snapshot=lambda: dict(ticket)),
               source_choice={'generation': 1, 'retry_changed': False, 'retry_ref': None,
                              'pending': False, 'auto_required': False, 'mail_export_source': False},
               source_label=Value(''), route_scope=Value('当前选中资料'), task_status=Value(''),
               task_text=Value(ticket['text']), NATIVE_MODE=NATIVE_MODE,
               main_inputs=main_inputs, _validate_source_file=lambda p: Path(p),
               open_native_dsh=lambda **kwargs: calls.append(kwargs))
    load_main_functions(env, 'start_task')
    return env, calls


def test_actual_main_start_only_offers_review_and_keeps_ticket(entry):
    env, calls = entry
    env['start_task']()
    assert len(calls) == 1 and calls[0]['handoff'] is True
    assert calls[0]['inputs'] is None
    assert calls[0]['context']['draft'] == env['task_draft'].snapshot()
    assert env['active']['kind'] is None  # no planner/launcher/claim reachable


def test_actual_main_start_blocks_managed_source_before_handoff(entry):
    env, calls = entry
    env['source_choice']['artifact_ref'] = {'artifact': 'prior.docx'}
    env['start_task']()
    assert not calls and '原核验' in env['task_status'].get()


def test_actual_main_start_honors_explicit_empty_source(entry):
    env, calls = entry
    env['native_carry'].set(False)
    env['start_task']()
    assert calls[0]['inputs'] == []


def test_legacy_mode_remains_available_without_native_handoff(entry):
    env, calls = entry
    env['execution_mode'].set(LEGACY_MODE)
    env['task_text'].set('')
    env['start_task']()
    assert not calls and '4000' in env['task_status'].get()


def test_explicit_mail_entry_keeps_original_source_checks(entry):
    env, calls = entry
    env['update_mail_understanding_button'] = lambda: None
    env['start_task'](mail_understanding=True)
    assert not calls and '邮件' in env['task_status'].get()


def test_actual_submit_updates_main_status_even_without_draft_binding(entry):
    env, calls = entry
    before = env['task_draft'].snapshot()
    load_main_functions(env, 'native_main_submitted')
    env['native_main_submitted']({}, None)
    assert '正在执行' in env['task_status'].get()
    assert env['task_draft'].snapshot() == before and not calls


def test_unbound_completion_updates_status_without_clearing_main(entry):
    env, _ = entry
    before = env['task_draft'].snapshot()
    load_main_functions(env, 'native_main_completed')
    env['native_main_completed']({}, {'status': 'execution_completed', 'artifacts': []}, None)
    assert '未产生可续用成果' in env['task_status'].get()
    assert env['task_draft'].snapshot() == before


@pytest.mark.parametrize('change', ['draft', 'source', 'mode', 'carry', 'batch', None])
def test_completion_does_not_clear_new_main_intent(entry, change):
    env, calls = entry
    env['start_task']()
    context = calls[0]['context']
    env['task_draft'].unchanged = lambda ticket: change != 'draft'
    if change == 'source': env['source_choice']['generation'] += 1
    if change == 'mode': env['execution_mode'].set(LEGACY_MODE)
    if change == 'carry': env['native_carry'].set(False)
    if change == 'batch': env['route_scope'].set('当前成果批次')
    cleared = []
    env['task_draft'].complete = lambda ticket: cleared.append(ticket) or True
    env['instruction_state'] = Value('')
    load_main_functions(env, 'native_handoff_current', 'native_main_completed')
    env['native_main_completed']({}, {'status': 'execution_completed'}, context)
    assert bool(cleared) == (change is None)
    assert '未产生可续用成果' in env['task_status'].get()
    assert '全部完成' not in env['instruction_state'].get()
