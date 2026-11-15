"""Native Chat Completions validation; no credentials, network or accounting.

PNG data URLs use the existing image limits. Remote URLs, JPEG, audio and file
blocks are intentionally unsupported rather than silently dropped.
"""
import base64
from copy import deepcopy
import json
import re

from . import model_images


_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}')


def _require(ok, code='model_chat_input_invalid'):
    if not ok:
        raise ValueError(code)


def _calls(calls, *, names=None):
    _require(type(calls) is list and 1 <= len(calls) <= 128)
    ids = set()
    for call in calls:
        _require(type(call) is dict and set(call) == {'id', 'type', 'function'})
        _require(call['type'] == 'function' and type(call['id']) is str
                 and 1 <= len(call['id']) <= 256 and call['id'] not in ids)
        fn = call['function']
        _require(type(fn) is dict and set(fn) == {'name', 'arguments'}
                 and type(fn['name']) is str and _NAME.fullmatch(fn['name'])
                 and type(fn['arguments']) is str)
        _require(names is None or fn['name'] in names)
        ids.add(call['id'])
    return ids


def prepare(messages, tools):
    """Detach input and return transport fields, image-free bound fields, PNGs."""
    _require(type(messages) is list and 1 <= len(messages) <= 1024
             and type(tools) is list and len(tools) <= 128)
    try:
        encoded = json.dumps({'messages': messages, 'tools': tools}, ensure_ascii=False,
                             allow_nan=False, separators=(',', ':')).encode('utf-8')
        _require(len(encoded) <= 12 * 1024 * 1024)
        fields = json.loads(encoded)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ValueError('model_chat_input_invalid') from None
    names = set()
    for tool in fields['tools']:
        _require(type(tool) is dict and set(tool) == {'type', 'function'}
                 and tool['type'] == 'function')
        fn = tool['function']
        _require(type(fn) is dict and {'name', 'parameters'} <= set(fn)
                 and set(fn) <= {'name', 'description', 'parameters', 'strict'}
                 and type(fn['name']) is str and _NAME.fullmatch(fn['name'])
                 and fn['name'] not in names and type(fn['parameters']) is dict
                 and ('description' not in fn or type(fn['description']) is str)
                 and ('strict' not in fn or type(fn['strict']) is bool))
        names.add(fn['name'])
    bounded = deepcopy(fields)
    images, pending, seen = [], set(), set()
    for message, bound in zip(fields['messages'], bounded['messages']):
        _require(type(message) is dict and message.get('role') in
                 {'system', 'developer', 'user', 'assistant', 'tool'})
        role = message['role']
        allowed = {'role', 'content', 'name'}
        if role == 'assistant':
            allowed |= {'tool_calls', 'refusal'}
        if role == 'tool':
            allowed.add('tool_call_id')
        _require(set(message) <= allowed and ('name' not in message or
                 type(message['name']) is str and _NAME.fullmatch(message['name'])))
        if role == 'tool':
            identifier = message.get('tool_call_id')
            _require(type(identifier) is str and identifier in pending)
            pending.remove(identifier)
        else:
            _require(not pending)
        calls = message.get('tool_calls')
        if calls is not None:
            ids = _calls(calls)
            _require(not ids & seen)
            pending, seen = ids, seen | ids
        if 'refusal' in message:
            _require(message['refusal'] is None or type(message['refusal']) is str)
        content = message.get('content')
        if content is None:
            _require(role == 'assistant' and (calls or message.get('refusal')))
        elif type(content) is list:
            _require(bool(content))
            for block, bound_block in zip(content, bound['content']):
                _require(type(block) is dict)
                if block.get('type') == 'text':
                    _require(set(block) == {'type', 'text'} and type(block['text']) is str)
                    continue
                _require(role == 'user' and set(block) == {'type', 'image_url'}
                         and block['type'] == 'image_url', 'model_chat_content_unsupported')
                image = block['image_url']
                _require(type(image) is dict and {'url'} <= set(image) <= {'url', 'detail'}
                         and image.get('detail', 'auto') in {'auto', 'low', 'high'})
                url = image['url']
                _require(type(url) is str and url.startswith('data:image/png;base64,'),
                         'model_chat_image_unsupported')
                try:
                    images.append(base64.b64decode(url.split(',', 1)[1], validate=True))
                except (ValueError, UnicodeError):
                    raise ValueError('model_image_invalid') from None
                bound_block['image_url']['url'] = ''
        else:
            _require(type(content) is str)
    _require(not pending)
    images = model_images.validate_png_images(images)
    if not tools:
        fields.pop('tools')
        bounded.pop('tools')
    return fields, bounded, images


def completed(data, tools):
    """Require a complete assistant turn, returning the unmodified completion."""
    try:
        choices = data.get('choices')
        _require(type(choices) is list and len(choices) == 1)
        choice = choices[0]
        _require(type(choice) is dict and choice.get('finish_reason') in {'stop', 'tool_calls'})
        message = choice.get('message')
        _require(type(message) is dict and message.get('role') == 'assistant')
        content, calls = message.get('content'), message.get('tool_calls')
        _require((content is None or type(content) is str)
                 and (calls is None or type(calls) is list))
        if calls:
            _require(choice['finish_reason'] == 'tool_calls')
            _calls(calls, names={tool['function']['name'] for tool in tools})
        else:
            _require(choice['finish_reason'] == 'stop' and
                     (type(content) is str and bool(content.strip()) or
                      type(message.get('refusal')) is str and bool(message['refusal'])))
    except (ValueError, TypeError, KeyError):
        raise ValueError('model_chat_response_incomplete') from None
    return data
