"""Exact projection used by the pinned DSH read-only tool-result pruner.

No receipts are rewritten. Action results and conversation identity stay exact;
only an existing long read result may have the SDK's fixed middle replacement.
"""
import json
import math

POLICY = 'dsh-readonly-codepoints-8192-4096-1024-v1'
MARKER = '\n\n[... tool result middle pruned ...]\n\n'
READS = {'read', 'glob', 'grep', 'mcp__agent-desktop__desktop_snapshot',
         'mcp__agent-desktop__desktop_get', 'mcp__agent-desktop__desktop_is'}


def prune(text):
    if type(text) is not str or len(text) <= 8192:
        return None
    return text[:4096] + MARKER + text[-1024:]


def _equal(a, b):
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


def history_prefix(messages, expected, *, allow_prune=False):
    if (type(messages) is not list or any(type(m) is not dict for m in messages)
            or type(expected) is not list or not expected):
        return False
    actual = [message for message in messages if type(message) is dict and message.get('role') != 'system']
    count = len(expected)
    if len(actual) < count:
        return False
    names = {}
    for original, current in zip(expected, actual):
        if type(original) is not dict:
            return False
        if original.get('role') == 'assistant':
            for call in original.get('tool_calls') or []:
                call_id = call.get('id')
                if not call_id or call_id in names:
                    return False
                names[call_id] = call.get('function', {}).get('name')
        if _equal(original, current):
            continue
        if (not allow_prune or original.get('role') != 'tool'
                or names.get(original.get('tool_call_id')) not in READS):
            return False
        replacement = prune(original.get('content'))
        if replacement is None or not _equal({**original, 'content': replacement}, current):
            return False
    return True


def resume_prefix(messages, expected, *, allow_prune=False):
    if not history_prefix(messages, expected, allow_prune=allow_prune):
        return False
    actual = [m for m in messages if m.get('role') != 'system']
    count = len(expected)
    return (len(actual) > count and actual[count].get('role') == 'user'
            and bool(actual[count].get('content')))


def first_resume_call(requests, expected):
    """One immutable exact first child request must precede projected requests."""
    matches = [key for key, request in requests.items()
               if sum(m.get('role') != 'system' for m in request.get('messages', [])) == len(expected) + 1
               and resume_prefix(request.get('messages'), expected)]
    if len(matches) != 1:
        raise ValueError('native_gateway_resume_first_request_unproven')
    return matches[0]


def validate_first_order(intents, first):
    times = {key: row.get('started_at') for key, row in intents.items()}
    if (first not in times or any(type(t) not in (int, float) or not math.isfinite(t) or t <= 0 for t in times.values())
            or any(times[first] >= t for key, t in times.items() if key != first)):
        raise ValueError('native_gateway_resume_first_request_order_invalid')
