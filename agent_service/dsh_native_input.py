"""Lossless request projections; raw history remains in the gateway.

The legacy browser policy shares identical later snapshots. Explicit v2 also
encodes repeated JSON object columns once, retaining every value and tree edge.
Neither policy summarizes, truncates or deletes history/tool calls.
"""
from copy import deepcopy
from hashlib import sha256
import json


VERSION = 'native-exact-browser-tail-v1'
JSON_SHAPES_VERSION = 'native-readonly-json-shapes-v2'
JSON_SHAPES_FORMAT = 'jarvis-lossless-json-shapes-v1'
JSON_SHAPES_LEGEND = ('Each object is [shape index, values in column order]; each array is '
                      '["[]", items]. All strings and scalars retain their original values.')
SNAPSHOT = 'mcp__playwright-mcp__browser_snapshot'
NAVIGATE = 'mcp__playwright-mcp__browser_navigate'
DESKTOP_SNAPSHOT = 'mcp__agent-desktop__desktop_snapshot'


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _results(messages, names=(SNAPSHOT, NAVIGATE)):
    calls, results, seen = {}, [], set()
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return []
        if message.get('role') == 'assistant':
            tool_calls = message.get('tool_calls', [])
            if not isinstance(tool_calls, list):
                return []
            for call in tool_calls:
                if not isinstance(call, dict) or not isinstance(call.get('function'), dict):
                    return []
                identifier = call.get('id')
                if not isinstance(identifier, str) or identifier in calls:
                    return []
                calls[identifier] = (index, call['function'].get('name'))
        elif message.get('role') == 'tool':
            identifier = message.get('tool_call_id')
            if not isinstance(identifier, str) or identifier not in calls or identifier in seen:
                return []
            seen.add(identifier)
            name = calls[identifier][1]
            content = message.get('content')
            if name in names and isinstance(content, str):
                results.append((index, identifier, name, content))
    return results


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('native_json_shapes_duplicate_key')
        result[key] = value
    return result


def _load_json(text):
    def invalid_constant(value):
        raise ValueError('native_json_shapes_nonfinite_number')
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=invalid_constant)


def _refs(value):
    if isinstance(value, dict):
        return ([value['ref_id']] if 'ref_id' in value else []) + [
            ref for item in value.values() for ref in _refs(item)]
    if isinstance(value, list):
        return [ref for item in value for ref in _refs(item)]
    return []


def restore_readonly_content(content):
    """Decode the fixed lossless wire format; its digest binds original bytes."""
    wrapper = _load_json(content)
    if (type(wrapper) is not dict or set(wrapper) != {'format', 'legend', 'source_sha256', 'shapes', 'root'}
            or wrapper['format'] != JSON_SHAPES_FORMAT or wrapper['legend'] != JSON_SHAPES_LEGEND
            or type(wrapper['shapes']) is not list):
        raise ValueError('native_json_shapes_invalid_wrapper')
    shapes = wrapper['shapes']
    seen = set()
    for shape in shapes:
        if (type(shape) is not list or any(type(key) is not str for key in shape)
                or len(set(shape)) != len(shape) or tuple(shape) in seen):
            raise ValueError('native_json_shapes_invalid_shape')
        seen.add(tuple(shape))

    def unpack(value):
        if isinstance(value, dict):
            raise ValueError('native_json_shapes_unencoded_object')
        if not isinstance(value, list):
            return value
        if not value:
            raise ValueError('native_json_shapes_empty_row')
        if value[0] == '[]':
            return [unpack(item) for item in value[1:]]
        index = value[0]
        if type(index) is not int or not 0 <= index < len(shapes) or len(value) != len(shapes[index]) + 1:
            raise ValueError('native_json_shapes_invalid_row')
        return {key: unpack(item) for key, item in zip(shapes[index], value[1:])}

    original = encoded(unpack(wrapper['root'])).decode('utf-8')
    if sha256(original.encode('utf-8')).hexdigest() != wrapper['source_sha256']:
        raise ValueError('native_json_shapes_source_hash_mismatch')
    return original


def _columnar_snapshot(content):
    try:
        original = _load_json(content)
        if (type(original) is not dict or original.get('command') != 'snapshot' or original.get('ok') is not True
                or type(original.get('data')) is not dict or encoded(original).decode('utf-8') != content):
            return None
        data = original['data']
        refs = _refs(original)
        if (type(data.get('tree')) is not dict or type(data.get('window')) is not dict
                or type(data.get('ref_count')) is not int or data['ref_count'] != len(refs)
                or any(type(ref) is not str or not ref for ref in refs) or len(set(refs)) != len(refs)):
            return None
        shapes, indices = [], {}

        def pack(value):
            if isinstance(value, dict):
                keys = tuple(value)
                if keys not in indices:
                    indices[keys] = len(shapes)
                    shapes.append(list(keys))
                return [indices[keys], *[pack(item) for item in value.values()]]
            if isinstance(value, list):
                return ['[]', *[pack(item) for item in value]]
            return value

        root = pack(original)
        replacement = encoded({'format': JSON_SHAPES_FORMAT, 'legend': JSON_SHAPES_LEGEND,
            'source_sha256': sha256(content.encode('utf-8')).hexdigest(),
            'shapes': shapes, 'root': root}).decode('utf-8')
        restored = restore_readonly_content(replacement)
        if (restored != content or _refs(_load_json(restored)) != refs
                or len(encoded(replacement)) >= len(encoded(content))):
            return None
        return replacement, len(refs)
    except (ValueError, TypeError, RecursionError):
        return None


def project_request(body, policy=VERSION):
    if policy not in (VERSION, JSON_SHAPES_VERSION):
        raise ValueError('native_input_projection_policy_invalid')
    projected = deepcopy(body)
    changes, retained = [], []
    messages = body.get('messages', [])
    rows = _results(messages) if isinstance(messages, list) else []
    for index, identifier, name, content in reversed(rows):
        replaced = False
        if content.startswith(('### Page\n', '### Ran Playwright code\n')):
            for later_index, later_id, snapshot in retained:
                if content == snapshot:
                    prefix = ''
                elif name == NAVIGATE and content.endswith('\n\n' + snapshot):
                    prefix = content[:-len(snapshot)]
                else:
                    continue
                digest = sha256(snapshot.encode('utf-8')).hexdigest()
                reference = (f'[Exact repeated browser snapshot: read the complete later tool result '
                             f'{later_id}; UTF-8 SHA256 {digest}. Original result is retained in the raw request.]')
                replacement = prefix + reference
                if len(replacement.encode('utf-8')) >= len(content.encode('utf-8')):
                    continue
                projected['messages'][index]['content'] = replacement
                changes.append({'message_index': index, 'tool_call_id': identifier,
                    'retained_message_index': later_index, 'retained_tool_call_id': later_id,
                    'snapshot_sha256': digest, 'original_content_sha256': sha256(content.encode('utf-8')).hexdigest(),
                    'projected_content_sha256': sha256(replacement.encode('utf-8')).hexdigest()})
                replaced = True
                break
        if (not replaced and name == SNAPSHOT and len(content.encode('utf-8')) >= 1024
                and content.startswith('### Page\n') and '\n### Snapshot\n' in content):
            retained.append((index, identifier, content))
    readonly_changes = []
    if policy == JSON_SHAPES_VERSION and isinstance(messages, list):
        for index, identifier, name, content in _results(messages, (DESKTOP_SNAPSHOT,)):
            packed = _columnar_snapshot(content)
            if packed is None:
                continue
            replacement, ref_count = packed
            projected['messages'][index]['content'] = replacement
            readonly_changes.append({'message_index': index, 'tool_call_id': identifier, 'tool_name': name,
                'format': JSON_SHAPES_FORMAT, 'ref_count': ref_count,
                'original_content_sha256': sha256(content.encode('utf-8')).hexdigest(),
                'projected_content_sha256': sha256(replacement.encode('utf-8')).hexdigest()})
    original, wire = encoded(body), encoded(projected)
    if len(wire) >= len(original):
        projected, wire, changes = deepcopy(body), original, []
        readonly_changes = []
    proof = {'schema': 1, 'version': policy,
        'raw_sha256': sha256(original).hexdigest(), 'wire_sha256': sha256(wire).hexdigest(),
        'raw_bytes': len(original), 'wire_bytes': len(wire),
        'replacements': sorted(changes, key=lambda c: c['message_index'])}
    if policy == JSON_SHAPES_VERSION:
        proof['readonly_replacements'] = readonly_changes
    return projected, proof
