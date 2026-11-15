from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service.dsh_native_input import (DESKTOP_SNAPSHOT, JSON_SHAPES_FORMAT, JSON_SHAPES_VERSION,
    NAVIGATE, SNAPSHOT, VERSION, encoded, project_request, restore_readonly_content)


PAGE = '### Page\n- Page URL: https://example.org/\n### Snapshot\n' + '正文\n' * 600


def pair(identifier, name, content):
    return [{'role': 'assistant', 'tool_calls': [{'id': identifier, 'type': 'function',
        'function': {'name': name, 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': identifier, 'content': content}]


def body(*parts):
    return {'model': 'fixed', 'messages': sum(parts, []), 'tools': []}


def test_reference_keeps_latest_full_snapshot_and_original_unmodified():
    raw = body(pair('a', SNAPSHOT, PAGE), pair('b', SNAPSHOT, PAGE))
    original = deepcopy(raw)
    wire, proof = project_request(raw)
    assert raw == original
    assert wire['messages'][3]['content'] == PAGE
    assert 'later tool result b' in wire['messages'][1]['content']
    assert len(wire['messages']) == len(raw['messages'])
    assert proof['wire_bytes'] < proof['raw_bytes']
    assert proof['replacements'][0]['retained_message_index'] == 3
    assert project_request(raw) == (wire, proof)


def test_navigation_action_prefix_and_denial_remain_exact():
    prefix = '### Ran Playwright code\n```js\nawait page.goto(url);\n```\n\n'
    raw = body(pair('a', NAVIGATE, prefix + PAGE),
               pair('deny', 'mcp__playwright-mcp__browser_click', 'Error: unknown; do not replay'),
               pair('b', SNAPSHOT, PAGE))
    wire, proof = project_request(raw)
    assert wire['messages'][1]['content'].startswith(prefix)
    assert wire['messages'][2:4] == raw['messages'][2:4]
    assert len(proof['replacements']) == 1


@pytest.mark.parametrize('changed', [PAGE + 'x', PAGE.replace('example.org', 'another.org'),
    'Error: ' + PAGE, PAGE.replace('正文', '正文2'), [{'type': 'text', 'text': PAGE}]])
def test_nonidentical_or_error_or_block_content_never_removed(changed):
    raw = body(pair('a', SNAPSHOT, PAGE), pair('b', SNAPSHOT, changed))
    wire, proof = project_request(raw)
    assert wire == raw and not proof['replacements']


@pytest.mark.parametrize('invalid', ['duplicate_call', 'duplicate_result', 'unpaired_result', 'null_call_list'])
def test_broken_tool_pairing_disables_projection(invalid):
    raw = body(pair('a', SNAPSHOT, PAGE), pair('b', SNAPSHOT, PAGE))
    if invalid == 'duplicate_call':
        raw['messages'][2]['tool_calls'][0]['id'] = 'a'
    elif invalid == 'duplicate_result':
        raw['messages'].append(deepcopy(raw['messages'][1]))
    elif invalid == 'null_call_list':
        raw['messages'][0]['tool_calls'] = None
    else:
        raw['messages'][1]['tool_call_id'] = 'missing'
    wire, proof = project_request(raw)
    assert wire == raw and not proof['replacements']


def test_no_reference_chain_or_missing_full_target():
    raw = body(*(pair(name, SNAPSHOT, PAGE) for name in ('a', 'b', 'c')))
    wire, proof = project_request(raw)
    assert [row['retained_tool_call_id'] for row in proof['replacements']] == ['c', 'c']
    assert wire['messages'][-1]['content'] == PAGE


def test_small_duplicate_and_other_tool_results_unchanged():
    raw = body(pair('a', SNAPSHOT, 'small'), pair('b', SNAPSHOT, 'small'),
               pair('c', 'read', PAGE), pair('d', 'read', PAGE))
    assert project_request(raw)[0] == raw


def desktop_content():
    nodes = [{'available_actions': ['Select', 'SetFocus'], 'children': [],
        'name': f'目标文件 {i} 汉字😀', 'ref_id': f's-original-node-{i}',
        'native_id': {'kind': 'uia', 'value': [0, i]}, 'role': 'list item',
        'role_description': '列表项', 'states': {'selected': False},
        'value': None, 'optional': 0 if i % 2 else '[]'} for i in range(100)]
    return encoded({'command': 'snapshot', 'ok': True, 'version': '1.3.1',
        'data': {'app': 'explorer.exe', 'complete': True, 'snapshot_id': 's-original',
            'ref_count': len(nodes), 'tree': {'children': nodes},
            'window': {'id': 'window-original', 'title': '原窗口'}}}).decode('utf-8')


def test_explicit_shapes_policy_roundtrips_all_values_and_preserves_all_other_input():
    snapshot = desktop_content()
    raw = body([{'role': 'system', 'content': '系统规则不变'}, {'role': 'user', 'content': snapshot}],
        pair('desktop', DESKTOP_SNAPSHOT, snapshot), pair('write', 'write', snapshot),
        pair('action', 'mcp__agent-desktop__desktop_select', snapshot))
    raw['tools'] = [{'type': 'function', 'function': {'name': DESKTOP_SNAPSHOT, 'description': snapshot}}]
    before = deepcopy(raw)
    wire, proof = project_request(raw, JSON_SHAPES_VERSION)
    assert raw == before
    packed = wire['messages'][3]['content']
    assert restore_readonly_content(packed) == snapshot
    assert json.loads(packed)['format'] == JSON_SHAPES_FORMAT
    for i in range(100):
        assert f's-original-node-{i}' in packed
        assert f'目标文件 {i} 汉字😀' in packed
    wire['messages'][3]['content'] = snapshot
    assert wire == before
    assert proof['version'] == JSON_SHAPES_VERSION and proof['wire_bytes'] < proof['raw_bytes'] * .95
    assert len(encoded(packed)) < len(encoded(snapshot)) * .7
    assert proof['readonly_replacements'][0]['ref_count'] == 100
    assert project_request(raw) == project_request(raw, VERSION)
    assert project_request(raw)[0] == raw


@pytest.mark.parametrize('damage', ['shape', 'row', 'boolean_shape_id', 'ref', 'legend', 'source_hash', 'extra'])
def test_shapes_decoder_rejects_tampered_content(damage):
    wire, _ = project_request(body(pair('desktop', DESKTOP_SNAPSHOT, desktop_content())), JSON_SHAPES_VERSION)
    wrapper = json.loads(wire['messages'][1]['content'])
    if damage == 'shape': wrapper['shapes'][0].append(wrapper['shapes'][0][0])
    elif damage == 'row': wrapper['root'].append(None)
    elif damage == 'boolean_shape_id': wrapper['root'][0] = False
    elif damage == 'ref':
        text = encoded(wrapper).decode('utf-8').replace('s-original-node-50', 'tampered-node-50')
        wrapper = json.loads(text)
    elif damage == 'legend': wrapper['legend'] += 'changed'
    elif damage == 'source_hash': wrapper['source_sha256'] = '0' * 64
    else: wrapper['extra'] = 'not part of format'
    with pytest.raises(ValueError):
        restore_readonly_content(encoded(wrapper).decode('utf-8'))


@pytest.mark.parametrize('damage', ['duplicate_call', 'duplicate_result', 'unbound', 'null_call_list',
    'noncanonical', 'duplicate_json_key', 'failed', 'wrong_command', 'missing_tree', 'wrong_ref_count',
    'duplicate_ref', 'nonstr_ref', 'nonfinite', 'already_packed', 'block_content', 'small'])
def test_shapes_policy_skips_unproven_bindings_and_unknown_or_noncanonical_content(damage):
    snapshot = desktop_content()
    raw = body(pair('desktop', DESKTOP_SNAPSHOT, snapshot))
    if damage == 'duplicate_call': raw['messages'][0]['tool_calls'] *= 2
    elif damage == 'duplicate_result': raw['messages'].append(deepcopy(raw['messages'][1]))
    elif damage == 'unbound': raw['messages'][1]['tool_call_id'] = 'missing'
    elif damage == 'null_call_list': raw['messages'][0]['tool_calls'] = None
    elif damage == 'noncanonical': raw['messages'][1]['content'] = json.dumps(json.loads(snapshot), ensure_ascii=False)
    elif damage == 'duplicate_json_key': raw['messages'][1]['content'] = snapshot.replace('"ok":true', '"ok":true,"ok":true')
    elif damage == 'nonfinite': raw['messages'][1]['content'] = snapshot.replace('"ok":true', '"ok":NaN')
    elif damage == 'already_packed': raw = project_request(raw, JSON_SHAPES_VERSION)[0]
    elif damage == 'block_content': raw['messages'][1]['content'] = [{'type': 'text', 'text': snapshot}]
    elif damage == 'small': raw['messages'][1]['content'] = '{"command":"snapshot","ok":true}'
    else:
        value = json.loads(snapshot)
        if damage == 'failed': value['ok'] = False
        elif damage == 'wrong_command': value['command'] = 'select'
        elif damage == 'missing_tree': del value['data']['tree']
        elif damage == 'wrong_ref_count': value['data']['ref_count'] += 1
        elif damage == 'duplicate_ref': value['data']['tree']['children'][1]['ref_id'] = 's-original-node-0'
        else: value['data']['tree']['children'][0]['ref_id'] = 123
        raw['messages'][1]['content'] = encoded(value).decode('utf-8')
    wire, proof = project_request(raw, JSON_SHAPES_VERSION)
    assert wire == raw and not proof['readonly_replacements']


def test_shapes_policy_composes_with_exact_browser_sharing_and_rejects_unknown_policy():
    raw = body(pair('a', SNAPSHOT, PAGE), pair('b', SNAPSHOT, PAGE),
        pair('desktop', DESKTOP_SNAPSHOT, desktop_content()))
    wire, proof = project_request(raw, JSON_SHAPES_VERSION)
    assert len(proof['replacements']) == len(proof['readonly_replacements']) == 1
    assert wire['messages'][3]['content'] == PAGE
    assert restore_readonly_content(wire['messages'][-1]['content']) == raw['messages'][-1]['content']
    with pytest.raises(ValueError, match='policy_invalid'):
        project_request(raw, 'unknown-policy')


def test_original_sdk_keeps_lossless_encoded_tool_result_exact(tmp_path):
    module = Path('data/dsh-native-182/runtime/node_modules/@deepseek-ai/dsh-llm/lib/index.js').resolve()
    if not module.is_file() or not shutil.which('node'):
        pytest.skip('installed original SDK needed for offline message oracle')
    raw = body(pair('desktop', DESKTOP_SNAPSHOT, desktop_content()))
    wire, _ = project_request(raw, JSON_SHAPES_VERSION)
    packed = wire['messages'][1]['content']
    fixture = tmp_path / 'content.json'
    fixture.write_text(json.dumps(packed), encoding='utf-8')
    script = ("const m=await import(process.argv[1]);const fs=await import('node:fs');"
        "const text=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));"
        "const msg=m.createToolResultMessage({toolCallId:'desktop',content:[{type:'text',text}]});"
        "process.stdout.write(JSON.stringify(msg.content));")
    result = subprocess.run(['node', '--input-type=module', '-e', script, module.as_uri(), str(fixture)],
        capture_output=True, text=True, encoding='utf-8', timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [{'type': 'text', 'text': packed}]
    assert restore_readonly_content(json.loads(result.stdout)[0]['text']) == raw['messages'][1]['content']


def test_actual_child_requests_have_measured_lossless_reduction_without_old_source_changes():
    root = Path('data/dsh-tasks/1d5e3ace14724b9a81a681d829fc9197/run/gateway')
    requests = sorted(root.glob('call-*/request.json'))
    if len(requests) != 3:
        pytest.skip('historical local child requests needed for size evidence')
    raw_bytes = wire_bytes = 0
    for request in requests:
        source = request.read_bytes()
        raw = json.loads(source)
        assert project_request(raw)[0] == raw
        wire, proof = project_request(raw, JSON_SHAPES_VERSION)
        assert len(proof['readonly_replacements']) == 2
        for replacement in proof['readonly_replacements']:
            index = replacement['message_index']
            assert restore_readonly_content(wire['messages'][index]['content']) == raw['messages'][index]['content']
        raw_bytes += proof['raw_bytes']
        wire_bytes += proof['wire_bytes']
        assert request.read_bytes() == source
    assert raw_bytes == 260697
    assert wire_bytes < raw_bytes * .86
