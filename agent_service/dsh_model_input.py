"""Versioned, conservative projection of DSH transport data for the cloud prompt."""
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from .computer import read_record
from .openmaus_gateway import _encode

CONTRACT = 'dsh-cloud-input-v1'
_UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z')


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value: raise ValueError('duplicate JSON key')
        value[key] = item
    return value


def _integer(token):
    if token == '-0': raise ValueError('negative integer zero')
    return int(token)


def _number(token):
    value = float(token)
    if not math.isfinite(value) or Decimal(token) != Decimal(str(value)):
        raise ValueError('lossy JSON number')
    return value


def _constant(token):
    raise ValueError('nonfinite JSON constant')


def project_input(request):
    """Keep semantic content and unknown shapes; remove only known DSH wrapping."""
    raw = {'messages': request['messages'], 'tools': request['tools']}
    projected = deepcopy(raw)
    counts = {'message_ids': 0, 'message_sources': 0, 'tool_json_blocks': 0}
    for message in projected['messages']:
        role = message.get('role')
        if type(role) is not str: continue
        source = {'system': {'kind': 'system-prompt'}, 'user': {'kind': 'user'},
                  'assistant': {'kind': 'model', 'provider': request['provider'], 'model': request['model']},
                  'tool': {'kind': 'tool', 'callId': message.get('toolCallId')}}.get(role)
        allowed = {'role', 'content', 'id', 'source'} | ({'toolCallId', 'isError'} if role == 'tool' else set())
        canonical = (source is not None and message.get('source') == source and set(message) <= allowed
                     and (role != 'tool' or type(message.get('toolCallId')) is str)
                     and ('id' not in message or type(message['id']) is str and _UUID.fullmatch(message['id']))
                     and ('isError' not in message or type(message['isError']) is bool))
        if not canonical: continue
        if 'id' in message:
            message.pop('id'); counts['message_ids'] += 1
        message.pop('source'); counts['message_sources'] += 1
        if role != 'tool' or type(message.get('content')) is not list: continue
        for index, block in enumerate(message['content']):
            if (type(block) is not dict or set(block) != {'type', 'text'}
                    or block['type'] != 'text' or type(block['text']) is not str): continue
            try:
                value = json.loads(block['text'], object_pairs_hook=_pairs, parse_int=_integer,
                                   parse_float=_number, parse_constant=_constant)
                if type(value) not in (dict, list): continue
                _encode(value)  # Lone surrogates and unsupported JSON must stay literal text.
            except (ValueError, TypeError, UnicodeError, RecursionError, ArithmeticError):
                continue
            candidate = {'type': 'json', 'value': value}
            if len(_encode(candidate)) > len(_encode(block)): continue
            message['content'][index] = candidate
            counts['tool_json_blocks'] += 1
    encoded = _encode(projected)
    record = {'schema': 1, 'contract': CONTRACT, 'request_sha256': sha256(_encode(request)).hexdigest(),
              'input': projected, 'user_sha256': sha256(encoded).hexdigest(),
              'raw_user_bytes': len(_encode(raw)), 'user_bytes': len(encoded), 'operations': counts}
    return record, encoded.decode('utf-8')


def verify_input_projection(call_root, intent):
    """Old raw-only proofs remain readable; new records must rebuild byte for byte."""
    try:
        model_started = Path(call_root).parent / 'started.json'
        anchor = read_record(model_started).get('input_contract') if model_started.exists() else None
        if intent.get('schema') == 1 and 'input_projection' not in intent and anchor is None:
            return None
        if intent.get('schema') != 2 or anchor != CONTRACT: raise ValueError('unknown input contract')
        expected, user = project_input(intent['request'])
        path = Path(call_root) / 'projection.json'
        saved = read_record(path)
        binding = {'contract': CONTRACT, 'sha256': sha256(path.read_bytes()).hexdigest()}
        if (intent['input_projection'] != binding or expected['request_sha256'] != intent['request_sha256']
                or _encode(saved) != _encode(expected)):
            raise ValueError('changed projection')
        return user
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        raise ValueError('dsh_model_input_projection_changed') from None
