"""One owned stdio MCP session. Never a generic tool or arbitrary-command gateway."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from contextlib import AsyncExitStack, contextmanager

from .computer import ComputerError, digest, write_new
from .windows_mcp import TOOLS, LIMIT, environment, match_snapshot, validate_action, verify_snapshot_policy


def publish(root, name, value):
    pending = root / (name + '.pending')
    write_new(pending, value)
    os.rename(pending, root / name)


@contextmanager
def phase(root, name):
    """Diagnostic timing only; partial starts never authorize readiness or input."""
    started, tick = time.time(), time.monotonic()
    write_new(root / f'timing-{name}-start.json', {'diagnostic_only': True, 'phase': name,
              'started_at': started})
    error = None
    try:
        yield
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        write_new(root / f'timing-{name}-end.json', {'diagnostic_only': True, 'phase': name,
                  'started_at': started, 'finished_at': time.time(),
                  'elapsed_seconds': time.monotonic() - tick, 'ok': error is None,
                  'error_type': error})


def text_result(result):
    if result.is_error:
        raise ComputerError('windows_mcp_tool_failed')
    texts = []
    for block in result.content:
        if block.type != 'text':
            raise ComputerError('windows_mcp_unexpected_image')
        item = block.text
        # FastMCP serializes a list[str] result into one JSON TextContent block.
        if item.lstrip().startswith('['):
            try:
                decoded = json.loads(item)
            except (ValueError, TypeError):
                decoded = None
            if type(decoded) is list:
                if not decoded or any(type(part) is not str for part in decoded):
                    raise ComputerError('windows_mcp_unexpected_content')
                item = '\n'.join(decoded)
        texts.append(item)
    text = '\n'.join(texts)
    if len(text) > LIMIT:
        raise ComputerError('windows_mcp_output_limit')
    return text


def point_guard(hwnd, point):
    import win32gui
    import win32api
    if win32gui.GetForegroundWindow() != hwnd:
        raise ComputerError('windows_mcp_foreground_changed')
    actual = win32gui.WindowFromPoint(tuple(point))
    if actual != hwnd and not win32gui.IsChild(hwnd, actual):
        raise ComputerError('windows_mcp_point_obscured')
    if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18, 91, 92)):
        raise ComputerError('windows_input_busy')


def scoped_snapshot(root, request, policy):
    """Reuse the pinned upstream public reader for exactly one approved HWND."""
    verify_snapshot_policy(policy, request['hwnd'], request['control'])
    if policy.get('tree_scope') not in {'owned_find_hwnd_v1', 'native_window_hwnd_v1'}:
        raise ComputerError('windows_mcp_snapshot_policy_invalid')
    from windows_mcp.desktop.service import Desktop
    started = time.time()
    desktop = Desktop()
    state = desktop.tree.get_state(request['hwnd'], [], use_dom=False)
    text = 'UI Tree:\n' + state.semantic_tree_to_string()
    if len(text) > LIMIT:
        raise ComputerError('windows_mcp_output_limit')
    write_new(root / 'snapshot.json', {'tool': 'windows_mcp.Tree.get_state',
        'arguments': {'active_window_handle': request['hwnd'], 'other_windows_handles': [], 'use_dom': False},
        'text': text, 'status': state.status, 'truncated': state.truncated,
        'element_limit': state.element_limit, 'snapshot_policy': policy,
        'started_at': started, 'finished_at': time.time()})
    if (state.status is not True or state.truncated is not False
            or state.element_limit != policy['max_tree_elements']):
        raise ComputerError('windows_mcp_snapshot_incomplete')
    verify_snapshot_policy(policy, request['hwnd'], request['control'])
    return text


async def prepare_snapshot(root, request, policy, call):
    if policy.get('tree_scope') in {'owned_find_hwnd_v1', 'native_window_hwnd_v1'}:
        return scoped_snapshot(root, request, policy)
    # Legacy schema1 remains readable without silently changing its scope.
    import win32gui
    hwnd, control = request['hwnd'], request['control']
    await call('WaitFor', {'condition': 'element_exists', 'text': control['name'],
               'window_name': win32gui.GetWindowText(hwnd), 'timeout': 3.0, 'interval': .2}, 'wait.json')
    return await call('Snapshot', {'use_vision': False, 'use_dom': False,
        'use_annotation': False, 'use_ui_tree': True,
        'region': list(win32gui.GetWindowRect(hwnd))}, 'snapshot.json')


async def prepare_session(root, request, policy, session, call, server):
    """Overlap only authorized local reads with an already-spawned server boot."""
    snapshot = None
    if policy.get('tree_scope') in {'owned_find_hwnd_v1', 'native_window_hwnd_v1'}:
        # No thread or shared snapshot cache: the same bounded public reader
        # runs once while the independent stdio child starts in its process.
        with phase(root, 'scoped_snapshot'):
            snapshot = scoped_snapshot(root, request, policy)
    with phase(root, 'server_initialize'):
        await session.initialize()
    with phase(root, 'server_tools'):
        listed = await session.list_tools()
        names = sorted(t.name for t in listed.tools)
        write_new(root / 'server.json', {**server, 'tools': names})
        if names != sorted(TOOLS):
            raise ComputerError('windows_mcp_tool_allowlist_mismatch')
    if snapshot is None:
        with phase(root, 'legacy_snapshot'):
            snapshot = await prepare_snapshot(root, request, policy, call)
    # The earlier tree cannot bypass a policy/owner change during startup.
    with phase(root, 'ready_guard'):
        verify_snapshot_policy(policy, request['hwnd'], request['control'])
        point = match_snapshot(snapshot, request['control'])
        point_guard(request['hwnd'], point)
    return snapshot, point


async def run(root):
    with phase(root, 'runtime_imports'):
        from importlib.metadata import version
        if (sys.version_info[:3] != (3, 14, 6) or version('mcp') != '2.3.0'
                or version('fastmcp') != '4.1.6' or version('windows-mcp') != '0.8.8'):
            raise ComputerError('windows_mcp_runtime_version_mismatch')
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    request = json.loads((root / 'request.json').read_text(encoding='utf-8'))
    control, hwnd = request['control'], request['hwnd']
    policy = request.get('snapshot_policy', {'schema': 1, 'max_tree_elements': 500,
                          'owner_window': None, 'dialog_window': None})
    verify_snapshot_policy(policy, hwnd, control)
    args = ['-B', '-m', 'windows_mcp', 'serve', '--transport', 'stdio', '--no-control',
            '--config', str(root / 'server.toml'), '--tools', ','.join(TOOLS)]
    parameters = StdioServerParameters(command=sys.executable, args=args,
        env=environment(root, max_tree_elements=policy['max_tree_elements']), cwd=str(root))
    with (root / 'server.log').open('w', encoding='utf-8') as log:
        async with AsyncExitStack() as stack:
            with phase(root, 'stdio_spawn'):
                read, write = await stack.enter_async_context(stdio_client(parameters, errlog=log))
            with phase(root, 'session_enter'):
                session = await stack.enter_async_context(ClientSession(read, write))

            async def call(tool, arguments, filename):
                before = time.time()
                result = await session.call_tool(tool, arguments)
                text = text_result(result)
                if tool == 'Snapshot' and 'UI Tree:' in text:
                    # Other desktop window titles are irrelevant to this scoped adapter.
                    text = 'UI Tree:' + text.split('UI Tree:', 1)[1]
                write_new(root / filename, {'tool': tool, 'arguments': arguments, 'text': text,
                          'started_at': before, 'finished_at': time.time()})
                return text

            snapshot, point = await prepare_session(root, request, policy, session, call,
                {'command': sys.executable, 'args': args, 'telemetry': False, 'control': False,
                 'transport': 'stdio', 'snapshot_policy': policy})
            publish(root, 'ready.json', {'ok': True, 'snapshot': snapshot,
                                        'request_sha256': digest(request)})
            # Parent rechecks native identity and journals intent before releasing this byte.
            if await asyncio.to_thread(sys.stdin.buffer.read, 1) != b'2':
                raise ComputerError('windows_mcp_dispatch_cancelled')
            dispatch = json.loads((root / 'dispatch.json').read_text(encoding='utf-8'))
            binding = json.loads((root / 'binding.json').read_text(encoding='utf-8'))
            if (dispatch['binding_sha256'] != digest(binding) or dispatch['point'] != point
                    or dispatch['hwnd'] != hwnd or dispatch['action'] != request['action']):
                raise ComputerError('windows_mcp_binding_changed')
            validate_action(control, dispatch['action'], dispatch['value'])
            point_guard(hwnd, point)
            tool, arguments = 'Click', {'loc': point, 'button': 'left', 'clicks': 1}
            write_new(root / 'mcp-intent.json', {'tool': tool, 'arguments': arguments,
                      'dispatch_sha256': digest(dispatch)})
            await call(tool, arguments, 'action.json')
            publish(root, 'result.json', {'ok': True, 'dispatch_sha256': digest(dispatch),
                                         'effects': 'dispatched_not_verified'})


def main():
    root = Path(sys.argv[1]).resolve()
    if sys.stdin.buffer.read(1) != b'1':
        return
    try:
        asyncio.run(run(root))
    except Exception as exc:
        import traceback
        # Local diagnostics only: no credential environment is inherited by this worker.
        (root / 'failure.txt').write_text(''.join(traceback.format_exception(exc)), encoding='utf-8')
        def code(e):
            if isinstance(e, ComputerError):
                return str(e)
            for child in getattr(e, 'exceptions', ()):
                found = code(child)
                if found != 'windows_mcp_failed':
                    return found
            return 'windows_mcp_failed'
        publish(root, 'error.json', {'ok': False, 'code': code(exc), 'error_type': type(exc).__name__})


if __name__ == '__main__':
    main()
