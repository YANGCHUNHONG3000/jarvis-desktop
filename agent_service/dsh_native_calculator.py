"""Calculator window binding and observed-state proof; no task planner or clicks.

The pinned community MCP owns dispatch. Reuse the existing native UIA identity
policy to bind the UWP child to its exact enclosing frame before every call.
"""
import json
from pathlib import Path
import subprocess
import sys
import re
from decimal import Decimal, InvalidOperation, localcontext

BUTTONS = {f'num{i}Button' for i in range(10)} | {
    'plusButton', 'minusButton', 'multiplyButton', 'divideButton', 'equalButton',
    'decimalSeparatorButton', 'clearButton'}
OPERATORS = {'plusButton': '+', 'minusButton': '-', 'multiplyButton': '*', 'divideButton': '/'}


def is_calculator(window):
    return str(window.get('app_name', '')).casefold().removesuffix('.exe') in {'calculatorapp', 'calculator', 'calc'}


def worker_arguments(request):
    if type(request) is dict and set(request) == {'window', 'expected'}:
        return request['window'], request['expected']
    # An already open GUI can still run the original discovery-only caller.
    # Preserve this read-only protocol while new callers bind a known child.
    if type(request) is dict and set(request) == {'id', 'title', 'app_name', 'pid', 'process_instance'}:
        return request, None
    raise ValueError('calculator_worker_arguments')


def resource_shape(window, resource):
    from .computer_uia import _profile
    return (type(resource) is dict and resource.get('profile') == 'calculator'
            and resource.get('surface_hwnd') == int(window['id'][2:])
            and type(resource.get('hwnd')) is int and resource['hwnd'] > 0
            and resource.get('pid') == window['pid'] and resource.get('title') == window['title']
            and type(resource.get('image')) is str and _profile(resource['image']) == 'calculator'
            and all(type(resource.get(k)) is str and resource[k] for k in ('created', 'class_name')))


def native_resource(window, expected=None):
    from . import computer_uia as uia
    import win32gui
    with uia._native():
        if expected is not None:
            if not resource_shape(window, expected):
                raise ValueError('calculator_window_unbound')
            # Discovery already supplied an exact child. Recheck its live
            # process generation/image/HWND and frame relationship instead of
            # enumerating every unrelated top-level application again.
            row = uia._recheck(expected)
            if win32gui.GetAncestor(row['hwnd'], 2) != int(window['id'][2:]):
                raise ValueError('calculator_window_unbound')
            value = {**row, 'surface_hwnd': int(window['id'][2:])}
            if value != expected:
                raise ValueError('calculator_window_unbound')
            return value
        rows = [r for r in uia.list_windows() if r['profile'] == 'calculator'
                and r['pid'] == window['pid'] and r['title'] == window['title']
                and win32gui.GetAncestor(r['hwnd'], 2) == int(window['id'][2:])]
        if len(rows) != 1:
            raise ValueError('calculator_window_unbound')
        row = uia._recheck(rows[0])
        return {**row, 'surface_hwnd': int(window['id'][2:])}


def live_resource(window, expected=None):
    from run_jarvis_desktop import desktop_python
    proc = subprocess.run([desktop_python(), '-B', '-m', __name__, '--status'],
        input=json.dumps({'window': window, 'expected': expected}).encode(), capture_output=True, timeout=15,
        cwd=Path(__file__).resolve().parents[1],
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    value = json.loads(proc.stdout.decode('utf-8'))
    if proc.returncode != 0 or value.get('ok') is not True or not resource_shape(window, value.get('resource')):
        raise ValueError('calculator_window_unbound')
    return value['resource']


def button(node):
    native = node.get('native_id', {})
    return (node.get('role') == 'button' and type(native) is dict
            and native.get('kind') == 'automation_id' and native.get('value') in BUTTONS
            and 'Click' in node.get('available_actions', [])
            and not {'disabled', 'offscreen', 'password', 'secure'} & set(node.get('states', [])))


def state(envelope):
    if envelope.get('ok') is not True or envelope.get('data', {}).get('complete') is not True:
        raise ValueError('calculator_capture_incomplete')
    rows = {}
    def visit(node):
        native = node.get('native_id', {})
        if isinstance(native, dict) and native.get('kind') == 'automation_id':
            key = native.get('value')
            if key in {'CalculatorResults', 'CalculatorExpression', 'Header'}:
                if key in rows or type(node.get('name')) is not str:
                    raise ValueError('calculator_display_ambiguous')
                rows[key] = node['name']
        for child in node.get('children', []):
            visit(child)
    visit(envelope['data']['tree'])
    if set(rows) != {'CalculatorResults', 'CalculatorExpression', 'Header'} or not rows['CalculatorResults']:
        raise ValueError('calculator_display_missing')
    return rows


def numeric(text):
    text = re.sub(r'^(?:显示为\s*|Display is\s*)', '', text).replace('\u200e', '').strip()
    if ',' in text:
        if not re.fullmatch(r'-?\d{1,3}(?:,\d{3})+(?:\.\d*)?', text):
            raise ValueError('calculator_number_grouping_unproven')
        text = text.replace(',', '')
    if not re.fullmatch(r'-?\d+(?:\.\d*)?', text):
        raise ValueError('calculator_number_unproven')
    return text


def expression(text):
    text = re.sub(r'^(?:表达式为\s*|Expression is\s*)', '', text).strip()
    for old, new in [('乘以', '*'), ('除以', '/'), ('加', '+'), ('减', '-'), ('等于', '='), ('×', '*'), ('÷', '/'), ('−', '-')]:
        text = text.replace(old, new)
    for token in re.findall(r'[\d,.]+', text):
        if ',' in token:
            text = text.replace(token, numeric(token))
    return text.replace('\u200e', '').replace(' ', '')


def target_value(node):
    return node['native_id']['value']


def expected(button_id, before, previous):
    """Small postcondition oracle for the already supported standard buttons.

    No input generation, expression planner, or click implementation lives here.
    Unsupported states are refused BEFORE dispatch, never guessed or retried.
    """
    result, expr = numeric(before['CalculatorResults']), expression(before['CalculatorExpression'])
    if '标准' not in before['Header'] and 'Standard' not in before['Header']:
        raise ValueError('calculator_mode_unsupported')
    if re.fullmatch(r'num[0-9]Button', button_id):
        digit = button_id[3]
        fresh = previous in OPERATORS or previous == 'equalButton' or expr.endswith('=')
        if previous is None and expr and not expr.endswith('='):
            raise ValueError('calculator_input_cursor_unknown')
        text = digit if fresh or result == '0' else result + digit
        return text, '' if expr.endswith('=') else expr
    if button_id == 'decimalSeparatorButton':
        if '.' in result and previous not in OPERATORS:
            raise ValueError('calculator_decimal_already_present')
        return ('0.' if previous in OPERATORS or expr.endswith('=') else result + '.'), '' if expr.endswith('=') else expr
    if button_id == 'clearButton':
        return '0', ''
    if button_id in OPERATORS:
        if expr and not expr.endswith('='):
            raise ValueError('calculator_chained_operator_unsupported')
        return result, result + OPERATORS[button_id]
    if button_id == 'equalButton':
        match = re.fullmatch(r'(-?\d+(?:\.\d*)?)([+*/-])', expr)
        if match is None or previous in OPERATORS or previous is None:
            raise ValueError('calculator_equal_state_unproven')
        left, right = Decimal(match[1]), Decimal(result)
        with localcontext() as context:
            context.prec = 28
            try:
                value = {'+': lambda: left + right, '-': lambda: left - right,
                         '*': lambda: left * right, '/': lambda: left / right}[match[2]]()
            except (InvalidOperation, ZeroDivisionError):
                raise ValueError('calculator_arithmetic_unsupported') from None
        return format(value, 'f'), expr + result + '='
    raise ValueError('calculator_button_unsupported')


def verified(envelope, before, after, button_id, previous):
    data = envelope.get('data', {})
    try:
        number, expr = expected(button_id, before, previous)
        actual = numeric(after['CalculatorResults'])
        return (envelope.get('ok') is True and data.get('action') == 'click'
                and data.get('disposition', {}).get('delivery') in {'delivered_verified', 'delivered_unverified'}
                and before['Header'] == after['Header']
                and (Decimal(actual) == Decimal(number) if button_id == 'equalButton' else actual == number)
                and (numeric(before['CalculatorResults']) != actual
                     or expression(before['CalculatorExpression']) != expression(after['CalculatorExpression']))
                and expression(after['CalculatorExpression']) == expr)
    except (KeyError, ValueError, InvalidOperation):
        return False


if __name__ == '__main__':
    try:
        if sys.argv[1:] != ['--status']:
            raise ValueError('calculator_worker_arguments')
        request = json.loads(sys.stdin.buffer.read(64001))
        window, expected = worker_arguments(request)
        print(json.dumps({'ok': True, 'resource': native_resource(window, expected)}, ensure_ascii=True))
    except Exception:
        print(json.dumps({'ok': False, 'error': 'calculator_window_unbound'}))
        raise SystemExit(1)
