"""Offline declarations and tamper checks; no native execution or qualification."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service import dsh_native_office_dependencies as dependencies
from agent_service import dsh_native_verification as verification
from agent_service.computer_agent_tools import _save
from agent_service.windows_task import _save as save_record


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def graph(tmp_path, monkeypatch):
    implementation = tmp_path / 'implementation' / 'adapter.py'
    implementation.parent.mkdir()
    implementation.write_bytes(b'implementation')
    monkeypatch.setattr(dependencies.adapter, '__file__', str(implementation))
    monkeypatch.setattr(dependencies.adapter, '_SOURCES', ('adapter.py',))
    original = tmp_path / 'original.docx'
    original.write_bytes(b'original')
    source = tmp_path / 'sources' / 'selected'
    write(source / 'source.json', {'original': str(original), 'public': {}})
    (source / 'source.docx').write_bytes(b'snapshot')
    run = tmp_path / 'goals' / (('a' * 64) + '.run')
    step = run / 'step-01'
    artifact = tmp_path / 'task' / 'edit' / 'edited-document.docx'
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b'artifact')
    goal = {'kind': 'interactive', 'browser': None, 'edits': [
        {'id': 'e1', 'source_root': str(source), 'after_browser': False, 'spec': {}}]}
    write(run.with_suffix('.json'), {'goal': goal})
    step.mkdir(parents=True)
    _save(step / 'environment-result.json', {'result': {'ok': True},
        'action': {'kind': 'office_edit'}, 'native': {'artifact': str(artifact)}})
    _save(artifact.parent / 'edit-manifest.json', {'source_root': str(source),
        'run': str(run), 'step': str(step), 'spec': {}})
    write(artifact.parent / 'worker-outcome.json', {'ok': True})
    write(artifact.parent / 'native-edit-receipt.json', {'artifact': str(artifact)})
    root = tmp_path / 'office'
    computer = root / 'computer' / ('computer-' + 'b' * 32)
    computer.mkdir(parents=True)
    records = [{'path': str(artifact), 'sha256': 'c' * 64}]
    refs = [{'kind': 'office_edit', 'artifact': str(artifact)}]
    save_record(root / 'session.json', {'records': records, 'artifact_refs': refs})
    save_record(root / 'computer.json', {'root': str(computer)})
    (root / 'requests').mkdir()
    return SimpleNamespace(root=root, computer=computer, original=original, source=source,
        run=run, step=step, artifact=artifact, implementation=implementation,
        approval={'records': records, 'artifact_refs': refs}, goal=goal,
        _evidence_paths=lambda pattern: root.glob(pattern))


def cached(graph, operation):
    key = dependencies.register_dependencies(graph)
    assert key is not None
    return verification.verified_call('office-test-proof', key, operation)


def test_closed_graph_has_immutable_complete_key_and_transaction_local_reuse(graph):
    calls = []
    with verification.verification_transaction() as transaction:
        key = dependencies.register_dependencies(graph)
        assert type(key) is tuple and str(graph.original) in key[2]
        assert str(graph.artifact.parent) in key[1]
        assert str(graph.run / 'continuation-claim.json') in key[3]
        assert cached(graph, lambda: calls.append(1) or {'ok': True}) == {'ok': True}
        assert cached(graph, lambda: calls.append(1) or {'ok': True}) == {'ok': True}
        assert calls == [1] and transaction.stats['hits'] == 1
    with verification.verification_transaction():
        cached(graph, lambda: calls.append(1))
    assert calls == [1, 1]


@pytest.mark.parametrize('target', ['worker', 'native_receipt', 'manifest', 'source',
                                  'snapshot', 'implementation', 'claim', 'added_file', 'optional_cli'])
def test_tampered_external_dependency_invalidates_cached_proof_at_exit(graph, target):
    paths = {
        'worker': graph.artifact.parent / 'worker-outcome.json',
        'native_receipt': graph.artifact.parent / 'native-edit-receipt.json',
        'manifest': graph.artifact.parent / 'edit-manifest.json',
        'source': graph.original,
        'snapshot': graph.source / 'source.docx',
        'implementation': graph.implementation,
        'claim': graph.run / 'continuation-claim.json',
        'added_file': graph.artifact.parent / 'new-receipt.json',
        'optional_cli': graph.implementation.parent.parent / 'run_jarvis_edit_adapter.py',
    }
    with pytest.raises(ValueError, match='verification_changed'):
        with verification.verification_transaction() as transaction:
            key = dependencies.register_dependencies(graph)
            assert key is not None
            verification.verified_call('office-test-proof', key, lambda: {'ok': True})
            paths[target].write_bytes(b'changed')
            # Ancestor reuse is provisional: exit checks reject the entire proof.
            assert verification.verified_call('office-test-proof', key,
                lambda: pytest.fail('Expected provisional cache hit')) == {'ok': True}
            assert transaction.stats['hits'] == 1


@pytest.mark.parametrize('route', ['action', 'creation', 'located', 'browser', 'recovery', 'recheck'])
def test_unclosed_routes_disable_ancestor_cache_and_preserve_original_reader(graph, route):
    if route in {'action', 'creation'}:
        graph.approval['artifact_refs'][0] = ({'kind': 'office_action', 'artifact': str(graph.artifact)}
            if route == 'action' else {'version': 1, 'artifact': str(graph.artifact)})
        (graph.root / 'session.json').unlink()
        save_record(graph.root / 'session.json', graph.approval)
    elif route in {'located', 'browser', 'recovery'}:
        goal = deepcopy(graph.goal)
        plan = {'goal': goal}
        if route == 'located':
            goal['edits'][0]['location'] = {}
        elif route == 'browser':
            goal['browser'] = {'mode': 'public_search'}
        else:
            plan['recovery'] = {'parent_run': str(graph.run)}
        write(graph.run.with_suffix('.json'), plan)
    else:
        (graph.step / 'environment-result.json').unlink()
        _save(graph.step / 'environment-result.json', {'result': {'ok': False},
            'action': {'kind': 'office_edit'}, 'native': {'artifact': str(graph.artifact)}})
    calls = []
    def original():
        calls.append(1)
        assert dependencies.register_dependencies(graph) is None
        return {'original': 'UNKNOWN stays UNKNOWN'}
    with verification.verification_transaction():
        for _ in range(2):
            assert verification.verified_call('parent', 1, original) == {
                'original': 'UNKNOWN stays UNKNOWN'}
    assert calls == [1, 1]


@pytest.mark.parametrize('state', ['unknown', 'missing', 'unsealed'])
def test_old_unknown_or_incomplete_session_is_never_closed(graph, state):
    if state == 'unsealed':
        write(graph.root / 'batch-01.json', {})
    else:
        save_record(graph.root / 'requests' / '0001.intent.json', {'name': 'office_edit'})
        if state == 'unknown':
            save_record(graph.root / 'requests' / '0001.result.json',
                        {'result': {'state': 'unknown', 'effects': 'unknown'}})
    with verification.verification_transaction():
        assert dependencies.register_dependencies(graph) is None


def test_scope_registration_keeps_live_qualification_outside_collector(graph, monkeypatch):
    monkeypatch.setattr(dependencies.adapter, 'status', lambda *a, **kw:
        pytest.fail('Historical scope registration must not replace live qualification'))
    with verification.verification_transaction():
        assert dependencies.register_scope_dependencies(graph.approval) is not None


def test_only_actual_closed_batch_runs_register_dynamic_inactivity(graph, monkeypatch):
    from agent_service import run_lifecycle
    # The edited-reference reader has no OS inactivity gate, even if its run has
    # lifecycle files. The batch reader below does have that gate.
    (graph.run / 'owner.lease').write_bytes(b'reference-only')
    run = graph.computer / 'goals' / (('d' * 64) + '.run')
    run.mkdir(parents=True)
    (run / 'owner.lease').write_bytes(b'batch')
    write(run.with_suffix('.json'), {'goal': graph.goal})
    save_record(graph.root / 'batch-01.json', {'plan': {'sha256': 'd' * 64}})
    write(graph.root / 'sealed-01.json', {})
    calls = []
    monkeypatch.setattr(run_lifecycle, 'assert_inactive', lambda value: calls.append(value))
    predicates = []
    def predicate(namespace, key, probe):
        predicates.append((namespace, key))
        probe()
    monkeypatch.setattr(verification, 'guard_predicate', predicate, raising=False)
    with verification.verification_transaction():
        assert dependencies.register_dependencies(graph) is not None
    assert calls == [run]
    assert predicates == [('office-run-inactive', str(run))]
    # Once closure fails, do not attach any new inactivity conditions to the
    # original reader. In particular, an unsupported late branch leaves no probe.
    calls.clear(); predicates.clear()
    write(graph.root / 'batch-02.json', {})
    with verification.verification_transaction():
        assert dependencies.register_dependencies(graph) is None
    assert calls == predicates == []


@pytest.mark.parametrize('prefix,expected', [(None, 1), (frozenset(), 0)])
def test_full_and_empty_prefix_have_distinct_inactivity_dependencies(graph, monkeypatch, prefix, expected):
    from agent_service import run_lifecycle
    run = graph.computer / 'goals' / (('d' * 64) + '.run')
    run.mkdir(parents=True)
    (run / 'owner.lease').write_bytes(b'batch')
    write(run.with_suffix('.json'), {'goal': graph.goal})
    save_record(graph.root / 'batch-01.json', {'plan': {'sha256': 'd' * 64}})
    write(graph.root / 'sealed-01.json', {})
    graph._evidence_paths = lambda pattern: [path for path in graph.root.glob(pattern)
        if prefix is None or path.relative_to(graph.root).as_posix() in prefix]
    calls = []
    monkeypatch.setattr(run_lifecycle, 'assert_inactive', lambda value: calls.append(value))
    monkeypatch.setattr(verification, 'guard_predicate', lambda namespace, key, probe: probe(), raising=False)
    with verification.verification_transaction():
        assert dependencies.register_dependencies(graph) is not None
    assert len(calls) == expected


def test_hardlink_external_source_is_rejected(graph):
    import os
    os.link(graph.original, graph.original.with_suffix('.linked'))
    with verification.verification_transaction():
        with pytest.raises(ValueError, match='verification_link_rejected'):
            dependencies.register_dependencies(graph)


def test_source_bound_never_claims_closed(graph):
    with verification.verification_transaction(max_paths=2):
        with pytest.raises(ValueError, match='verification_limit'):
            dependencies.register_dependencies(graph)
