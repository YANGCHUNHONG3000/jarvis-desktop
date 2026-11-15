from hashlib import sha256
from pathlib import Path
import json

import pytest


def test_recovery_ancestor_chain_only_accepts_explicit_repair_kinds(tmp_path, monkeypatch):
    from agent_service import office_action_batch as batch
    a, b, c = (tmp_path / name for name in ('a', 'b', 'c'))
    graph = {a:{'origin':{'kind':'saved_recheck','root':str(b)}},
             b:{'origin':{'kind':'preflight','root':str(c)}}, c:{}}
    monkeypatch.setattr(batch, '_load', lambda path:(Path(path), graph[Path(path)]))
    assert release._recovery_ancestors(a) == {b, c}
    graph[a] = {'origin':{'root':str(b)}}
    assert release._recovery_ancestors(a) == set()


def test_recovery_ancestor_cycle_denied(tmp_path, monkeypatch):
    from agent_service import office_action_batch as batch
    a, b = tmp_path/'a', tmp_path/'b'
    monkeypatch.setattr(batch, '_load', lambda path:(Path(path), {'origin':{'kind':'preflight','root':str(b if Path(path)==a else a)}}))
    with pytest.raises(ValueError, match='office_action_recovery_cycle'):
        release._recovery_ancestors(a)

from agent_service import office_action_release as release


def write_json(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')
    return sha256(path.read_bytes()).hexdigest()


def test_absent_release_denies_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    with pytest.raises((ValueError, OSError)):
        release.backend()


def test_changed_fingerprint_denies_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    write_json(tmp_path / 'release.json', {'fingerprint':'obsolete','evidence':[], 'review_sha256':'x', 'operations':['xlsx_sort','xlsx_filter','word_table_align']})
    monkeypatch.setattr(release, 'fingerprint', lambda: 'new')
    with pytest.raises((ValueError, OSError)):
        release.backend()


def test_new_release_is_additive_and_does_not_fallback_when_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    monkeypatch.setattr(release, 'fingerprint', lambda: 'new')
    legacy = tmp_path / 'release.json'
    write_json(legacy, {'fingerprint': 'legacy'})
    original = legacy.read_bytes()
    versioned = tmp_path / 'release-new.json'
    write_json(versioned, {'fingerprint': 'tampered'})
    seen = []
    real_read = release.read_record
    def capture(path): seen.append(path); return real_read(path)
    monkeypatch.setattr(release, 'read_record', capture)
    with pytest.raises(ValueError, match='release_changed'):
        release.backend()
    assert seen == [versioned]
    assert legacy.read_bytes() == original


def test_dangling_versioned_release_cannot_fallback(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(release, 'STORE', tmp_path)
    monkeypatch.setattr(release, 'fingerprint', lambda: 'new')
    path = tmp_path / 'release-new.json'
    try: os.symlink(tmp_path / 'absent.json', path)
    except OSError: pytest.skip('local symlink privilege unavailable')
    write_json(tmp_path / 'release.json', {'fingerprint': 'legacy'})
    seen = []
    real_read = release.read_record
    def capture(p): seen.append(p); return real_read(p)
    monkeypatch.setattr(release, 'read_record', capture)
    with pytest.raises((ValueError, OSError)):
        release.backend()
    assert seen == [path]


def test_modified_evidence_denies_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    monkeypatch.setattr(release, 'fingerprint', lambda: 'candidate')
    evidence = tmp_path / 'evidence.json'
    evidence.write_text('changed', encoding='utf-8')
    record = {'path':str(evidence), 'sha256':'0'*64, 'kind':'review'}
    write_json(tmp_path / 'release.json', {'fingerprint':'candidate','evidence':[record]*3,
        'review_sha256':'0'*64,'operations':['xlsx_sort','xlsx_filter','word_table_align']})
    with pytest.raises((ValueError, OSError)):
        release.backend()


def test_fake_review_and_arbitrary_files_cannot_qualify(tmp_path, monkeypatch):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    monkeypatch.setattr(release, 'fingerprint', lambda: 'candidate')
    review = tmp_path / 'review.json'
    review_sha = write_json(review, {'fingerprint':'candidate','approved':True})
    records = [{'path':str(review), 'sha256':review_sha, 'kind':'review'}]
    for kind in ('tests', 'native'):
        file = tmp_path / (kind + '.json')
        fake_sha = write_json(file, {'ok':True})
        records.append({'path':str(file), 'sha256':fake_sha, 'kind':kind})
    write_json(tmp_path / 'release.json', {'fingerprint':'candidate','evidence':records,
        'review_sha256':review_sha,'operations':['xlsx_sort','xlsx_filter','word_table_align']})
    with pytest.raises((ValueError, OSError)):
        release.backend()


def filter_patch_pair():
    """Independent old/new source fixtures: only the reviewed guard is replaced."""
    import ast
    from agent_service import office_edit
    helper = next(node for node in ast.parse(Path(office_edit.__file__).read_text(encoding='utf-8')).body
                  if isinstance(node, ast.FunctionDef) and node.name == '_filter_defined_names')
    common = '''def _observe(path, kind, observation_version=1):
    if kind == "document":
        return "unchanged Word behavior"
    observed = {"sheets": output}
GUARD
    return observed

def _native_readback(path):
    return "unchanged execution"
'''
    old = '''    if any(type(cell["value"]) is dict for sheet in output for cell in sheet["cells"]):
        workbook = _xml(parts["xl/workbook.xml"])
        if workbook.findall(f"{{{S}}}definedNames/{{{S}}}definedName"):
            raise EditError("edit_formula_unsupported")
        _formula_expectations(observed)'''
    new = '''    _filter_defined_names(parts, sheets)
    if any(type(cell["value"]) is dict for sheet in output for cell in sheet["cells"]):
        _formula_expectations(observed)'''
    return common.replace('GUARD', old).encode(), (ast.unparse(helper) + '\n\n' + common.replace('GUARD', new)).encode()


def test_filter_compatibility_accepts_only_exact_reviewed_patch():
    previous, current = filter_patch_pair()
    assert release._reviewed_filter_edit_compatible(previous, current)
    assert release._reviewed_filter_edit_compatible(previous.replace(b'\n', b'\r\n'), current)


def reviewed_access_pair():
    previous = Path(__file__).resolve().parents[1] / 'validation' / 'artifacts' / 'office-actions-20261108' / 'qualified-word-source' / 'windows_access.py'
    current = Path(release.__file__).with_name('windows_access.py')
    if not previous.is_file():
        pytest.skip('local authenticated native archive is not distributed')
    return previous.read_bytes(), current.read_bytes()


def test_mixed_document_compatibility_authenticates_exact_full_files():
    previous, current = reviewed_access_pair()
    assert release._reviewed_mixed_document_guard_compatible(previous, current)


def test_reviewed_mcp_extension_preserves_original_native_input_epoch():
    import ast
    previous, current = reviewed_access_pair()
    def epoch(source):
        matches = [node for node in ast.parse(source).body
                   if isinstance(node, ast.FunctionDef) and node.name == '_input_epoch']
        assert len(matches) == 1
        return ast.dump(matches[0], include_attributes=False)
    assert epoch(previous) == epoch(current)


@pytest.mark.parametrize('target', ['old', 'new', 'both'])
def test_reviewed_mcp_extension_rejects_changed_native_input_epoch(target):
    previous, current = reviewed_access_pair()
    assert previous.count(b'return info.time') == current.count(b'return info.time') == 1
    if target in {'old', 'both'}:
        previous = previous.replace(b'return info.time', b'return 0')
    if target in {'new', 'both'}:
        current = current.replace(b'return info.time', b'return 0')
    assert not release._reviewed_mixed_document_guard_compatible(previous, current)


@pytest.mark.parametrize('target', ['old', 'new', 'both', 'swap'])
def test_mixed_document_compatibility_rejects_all_unreviewed_source_changes(target):
    previous, current = reviewed_access_pair()
    if target in {'old', 'both'}:
        previous += b'\ndef changed_epoch():\n    return 0\n'
    if target in {'new', 'both'}:
        current += b'\ndef unrelated_guard():\n    return True\n'
    if target == 'swap':
        previous, current = current, previous
    assert not release._reviewed_mixed_document_guard_compatible(previous, current)


@pytest.mark.parametrize('kind', ['helper', 'word', 'native', 'extra_function', 'formula_guard', 'old_guard', 'duplicate_helper'])
def test_filter_compatibility_does_not_mask_observe_or_execution(kind):
    previous, current = filter_patch_pair()
    if kind == 'helper':
        current = current.replace(b"edit_formula_unsupported", b"weakened", 1)
    elif kind == 'word':
        current = current.replace(b'unchanged Word behavior', b'changed Word behavior')
    elif kind == 'native':
        current = current.replace(b'unchanged execution', b'changed execution')
    elif kind == 'extra_function':
        current += b'\ndef unrelated():\n    return 1\n'
    elif kind == 'formula_guard':
        current = current.replace(b'    _formula_expectations(observed)', b'    pass')
    elif kind == 'old_guard':
        previous = previous.replace(b'edit_formula_unsupported', b'previous_unreviewed')
    else:
        current += b'\ndef _filter_defined_names(parts, sheets):\n    pass\n'
    assert not release._reviewed_filter_edit_compatible(previous, current)


@pytest.mark.parametrize('word', [False, True])
@pytest.mark.parametrize('mutation', [None, 'office_action_host.py', 'office_source.py', 'windows_access.py', 'office_action_native.py', 'office_edit.py'])
def test_reviewed_execution_map_retains_other_file_and_function_guards(tmp_path, monkeypatch, word, mutation):
    prior = tmp_path / 'prior'
    current_dir = tmp_path / 'current'
    prior.mkdir()
    current_dir.mkdir()
    names = {'office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
             'office_edit.py', 'office_source.py', 'windows_access.py'}
    previous, current = filter_patch_pair()
    for name in names:
        old = new = b'def unchanged():\n    return 1\n'
        if name == 'office_edit.py':
            old, new = previous, current
        elif name == 'office_action_guard.py':
            old = b'self.hwnd = int(app.Hwnd)' if not word else b'self.hwnd = int(document.ActiveWindow.Hwnd if word else app.Hwnd)'
            new = b'self.hwnd = int(document.ActiveWindow.Hwnd if word else app.Hwnd)'
        (prior / name).write_bytes(old)
        (current_dir / name).write_bytes(new)
    mapping = {name: sha256((prior / name).read_bytes()).hexdigest() for name in names}
    mapping_path = prior / 'source-map.json'
    write_json(mapping_path, mapping)
    old_fingerprint = release.digest(mapping)
    compatibility = {'source_map': str(mapping_path), 'execution_fingerprint': old_fingerprint}
    if mutation:
        file = current_dir / mutation
        file.write_bytes(file.read_bytes() + b'\ndef unreviewed_execution():\n    return 2\n')
    monkeypatch.setattr(release, '__file__', str(current_dir / 'office_action_release.py'))
    assert release._reviewed_excel_compatible(compatibility, old_fingerprint, word=word) is (mutation is None)


@pytest.mark.parametrize('extra', sorted(release.ADDITIONAL_TESTS))
def test_qualification_requires_original_nine_and_accepts_reviewed_additional_tests(extra):
    assert release._qualification_test_files(sorted(release.REQUIRED_TESTS) + [extra])
    assert not release._qualification_test_files(sorted(release.REQUIRED_TESTS - {'test_office_action_native.py'}) + [extra])


@pytest.mark.parametrize('files', [None, ['arbitrary.py'], list(release.REQUIRED_TESTS) + ['arbitrary.py'],
                                  list(release.REQUIRED_TESTS) + ['../test_office_edit_filtered.py'],
                                  list(release.REQUIRED_TESTS) + ['test_office_action_native.py']])
def test_qualification_rejects_unreviewed_or_duplicate_file_sets(files):
    assert not release._qualification_test_files(files)


@pytest.mark.parametrize('kind,expected', [('valid_tests', 'native_invalid'), ('count', 'tests_failed'), ('hash', 'tests_changed')])
def test_additional_test_files_do_not_relax_log_count_or_hash_binding(tmp_path, monkeypatch, kind, expected):
    monkeypatch.setattr(release, 'STORE', tmp_path)
    monkeypatch.setattr(release, 'fingerprint', lambda: 'candidate')
    log = tmp_path / 'tests.log'
    log.write_text('38 passed' if kind == 'count' else '39 passed', encoding='utf-8')
    tests = {'fingerprint': 'candidate', 'exit_code': 0, 'files': sorted(release.REQUIRED_TESTS) + ['test_office_edit_filtered.py'],
             'passed': 39, 'log': {'path': str(log), 'sha256': '0' * 64 if kind == 'hash' else sha256(log.read_bytes()).hexdigest()}}
    tests_path = tmp_path / 'tests.json'
    tests_sha = write_json(tests_path, tests)
    native_path = tmp_path / 'native.json'
    native_sha = write_json(native_path, {'batches': [], 'receipts_sha256': release.digest([])})
    review_path = tmp_path / 'review.json'
    review_sha = write_json(review_path, {'fingerprint': 'candidate', 'approved': True, 'reviewer': 'independent fixture',
                           'tests_sha256': tests_sha, 'native_sha256': native_sha})
    evidence = [{'path': str(path), 'sha256': value, 'kind': label} for path, value, label in
                [(tests_path, tests_sha, 'tests'), (native_path, native_sha, 'native'), (review_path, review_sha, 'review')]]
    write_json(tmp_path / 'release.json', {'fingerprint': 'candidate', 'evidence': evidence, 'review_sha256': review_sha,
               'operations': ['xlsx_sort', 'xlsx_filter', 'word_table_align']})
    with pytest.raises(ValueError, match='office_action_release_' + expected):
        release.backend()


def recheck_archive_fixture(tmp_path, monkeypatch):
    archived, current = tmp_path / 'archived', tmp_path / 'current'
    archived.mkdir(); current.mkdir()
    base_names = {'office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
                  'office_edit.py', 'office_source.py', 'windows_access.py'}
    readonly_names = {'office_action_recheck.py', 'office_action_recheck_host.py'}
    old_edit, new_edit = filter_patch_pair()
    for name in base_names | readonly_names:
        previous = present = b'def unchanged():\n    return 1\n'
        if name == 'office_edit.py':
            previous, present = old_edit, new_edit
        (archived / name).write_bytes(previous)
        (current / name).write_bytes(present)
    mapping = {name: sha256((archived / name).read_bytes()).hexdigest() for name in base_names | readonly_names}
    base_map = {name: mapping[name] for name in base_names}
    write_json(archived / 'source-map.json', mapping)
    write_json(archived / 'base-source-map.json', base_map)
    writer_fp = release.digest(base_map)
    executed = release.digest({'base': writer_fp, **{name: mapping[name] for name in readonly_names}})
    monkeypatch.setattr(release, '__file__', str(current / 'office_action_release.py'))
    compatibility = {'source_map': str(archived / 'source-map.json'), 'execution_fingerprint': executed}
    return archived, current, mapping, base_map, compatibility, executed, writer_fp


def test_recheck_inheritance_authenticates_nested_readonly_fingerprint(tmp_path, monkeypatch):
    _, _, _, _, compatibility, executed, _ = recheck_archive_fixture(tmp_path, monkeypatch)
    assert release._recheck_compatible(compatibility, executed)


def test_writer_execution_fingerprint_cannot_qualify_readonly_recheck(tmp_path, monkeypatch):
    _, _, _, _, compatibility, _, writer_fp = recheck_archive_fixture(tmp_path, monkeypatch)
    compatibility['execution_fingerprint'] = writer_fp
    assert not release._recheck_compatible(compatibility, writer_fp)


@pytest.mark.parametrize('target', ['office_action_recheck.py', 'office_action_recheck_host.py',
                                 'office_action_host.py', 'office_action_native.py', 'office_action_guard.py',
                                 'office_source.py', 'windows_access.py'])
def test_recheck_compatibility_keeps_readonly_workers_and_base_execution_strict(tmp_path, monkeypatch, target):
    _, current, _, _, compatibility, executed, _ = recheck_archive_fixture(tmp_path, monkeypatch)
    file = current / target
    file.write_bytes(file.read_bytes() + b'\ndef changed_execution():\n    return 2\n')
    assert not release._recheck_compatible(compatibility, executed)


@pytest.mark.parametrize('mutation', ['archived_readonly', 'base_map', 'missing_readonly', 'wrong_fp', 'word_branch'])
def test_recheck_archive_rejects_tampering_or_unreviewed_word_change(tmp_path, monkeypatch, mutation):
    archived, current, mapping, base_map, compatibility, executed, _ = recheck_archive_fixture(tmp_path, monkeypatch)
    if mutation == 'archived_readonly':
        file = archived / 'office_action_recheck.py'
        file.write_bytes(file.read_bytes() + b'# changed archive\n')
    elif mutation == 'base_map':
        base_map['office_source.py'] = '0' * 64
        write_json(archived / 'base-source-map.json', base_map)
    elif mutation == 'missing_readonly':
        mapping.pop('office_action_recheck_host.py')
        write_json(archived / 'source-map.json', mapping)
    elif mutation == 'wrong_fp':
        executed = compatibility['execution_fingerprint'] = '0' * 64
    else:
        file = current / 'office_edit.py'
        file.write_bytes(file.read_bytes().replace(b'unchanged Word behavior', b'changed Word behavior'))
    assert not release._recheck_compatible(compatibility, executed)
