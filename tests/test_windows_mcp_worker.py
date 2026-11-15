"""MCP preparation ordering and fail-closed gates without UI or subprocesses."""
import asyncio
from contextlib import asynccontextmanager
import importlib.metadata
import json
import sys
from types import SimpleNamespace

import pytest

from agent_service import windows_mcp_worker as worker
from agent_service.computer import ComputerError, digest, write_new


@pytest.fixture
def transport(tmp_path, monkeypatch):
    events = []
    settings = {'scope': 'native_window_hwnd_v1', 'failure': None}
    control = {'type': 'TabItem', 'name': 'safe', 'bounds': [10, 20, 110, 60], 'runtime_id': [42, 7]}
    request = {'hwnd': 100, 'control': control, 'action': 'select',
               'snapshot_policy': {'schema': 3, 'tree_scope': settings['scope'], 'max_tree_elements': 500}}
    snapshot = 'UI Tree:\n(60,40) tab item "safe" [action:select]'

    def fail(stage):
        if settings['failure'] == stage:
            raise ComputerError('test_' + stage)

    @asynccontextmanager
    async def stdio(parameters, *, errlog):
        events.append('spawn')
        fail('stdio_spawn')
        try:
            yield object(), object()
        finally:
            events.append('stdio_closed')

    class Session:
        def __init__(self, *streams): pass
        async def __aenter__(self):
            events.append('session_enter')
            fail('session_enter')
            return self
        async def __aexit__(self, *error): events.append('session_closed')
        async def initialize(self):
            events.append('initialize')
            await asyncio.sleep(0)
            fail('server_initialize')
        async def list_tools(self):
            events.append('list_tools')
            await asyncio.sleep(0)
            names = [*worker.TOOLS, 'Unapproved'] if settings['failure'] == 'server_tools' else worker.TOOLS
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in names])
        async def call_tool(self, name, arguments):
            events.append(name)
            if name == 'Click':
                assert (tmp_path / 'ready.json').is_file() and 'dispatch_release' in events
            return SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text=snapshot)])

    def tree(*args):
        assert events[:2] == ['spawn', 'session_enter']
        assert 'initialize' not in events and 'list_tools' not in events
        events.append('scoped_snapshot')
        fail('scoped_snapshot')
        return snapshot

    def policy(*args):
        events.append('policy') if 'initialize' in events else None
        if 'initialize' in events:
            fail('ready_guard')

    def release(size):
        assert size == 1 and (tmp_path / 'ready.json').is_file()
        assert events.index('list_tools') < events.index('point_guard')
        events.append('dispatch_release')
        binding = {'point': [60, 40], 'control': control}
        write_new(tmp_path / 'binding.json', binding)
        write_new(tmp_path / 'dispatch.json', {'binding_sha256': digest(binding), 'point': [60, 40],
                  'hwnd': 100, 'action': 'select', 'value': ''})
        return b'2'

    monkeypatch.setattr(worker, 'sys', SimpleNamespace(version_info=(3, 14, 6), executable='pinned-python',
                        stdin=SimpleNamespace(buffer=SimpleNamespace(read=release))))
    monkeypatch.setattr(importlib.metadata, 'version', lambda name:
                        {'mcp': '2.3.0', 'fastmcp': '4.1.6', 'windows-mcp': '0.8.8'}[name])
    monkeypatch.setitem(sys.modules, 'mcp', SimpleNamespace(ClientSession=Session,
                        StdioServerParameters=lambda **kwargs: kwargs))
    monkeypatch.setitem(sys.modules, 'mcp.client.stdio', SimpleNamespace(stdio_client=stdio))
    monkeypatch.setitem(sys.modules, 'win32gui', SimpleNamespace(GetWindowText=lambda hwnd: 'safe',
                        GetWindowRect=lambda hwnd: (0, 0, 200, 200)))
    monkeypatch.setattr(worker, 'scoped_snapshot', tree)
    monkeypatch.setattr(worker, 'verify_snapshot_policy', policy)
    monkeypatch.setattr(worker, 'point_guard', lambda *args: events.append('point_guard'))

    def run():
        if settings['scope'] is None:
            request['snapshot_policy'] = {'schema': 1, 'max_tree_elements': 500,
                                          'owner_window': None, 'dialog_window': None}
        else:
            request['snapshot_policy']['tree_scope'] = settings['scope']
        write_new(tmp_path / 'request.json', request)
        return asyncio.run(worker.run(tmp_path))
    return tmp_path, events, settings, run


@pytest.mark.parametrize('scope', ['native_window_hwnd_v1', 'owned_find_hwnd_v1'])
def test_spawned_server_boot_overlaps_scoped_read_before_handshake(transport, scope):
    root, events, settings, run = transport
    settings['scope'] = scope
    run()
    assert events.index('spawn') < events.index('scoped_snapshot') < events.index('initialize')
    assert events.index('list_tools') < events.index('policy') < events.index('point_guard')
    assert events.index('point_guard') < events.index('dispatch_release') < events.index('Click')
    assert events[-2:] == ['session_closed', 'stdio_closed']
    for name in ('runtime_imports', 'stdio_spawn', 'session_enter', 'scoped_snapshot',
                 'server_initialize', 'server_tools', 'ready_guard'):
        start = json.loads((root / f'timing-{name}-start.json').read_text())
        end = json.loads((root / f'timing-{name}-end.json').read_text())
        assert end['ok'] and end['diagnostic_only'] and end['started_at'] == start['started_at']
        assert end['finished_at'] >= end['started_at'] and end['elapsed_seconds'] >= 0
    assert (root / 'mcp-intent.json').is_file()


@pytest.mark.parametrize('stage', ['stdio_spawn', 'session_enter', 'scoped_snapshot',
                                   'server_initialize', 'server_tools', 'ready_guard'])
def test_preparation_failure_records_phase_and_never_releases_ready_or_click(transport, stage):
    root, events, settings, run = transport
    settings['failure'] = stage
    with pytest.raises(ComputerError):
        run()
    end = json.loads((root / f'timing-{stage}-end.json').read_text())
    assert not end['ok'] and end['error_type'] == 'ComputerError' and end['diagnostic_only']
    assert end['finished_at'] >= end['started_at'] and end['elapsed_seconds'] >= 0
    assert not (root / 'ready.json').exists() and not (root / 'mcp-intent.json').exists()
    assert 'dispatch_release' not in events and 'Click' not in events
    if stage not in {'stdio_spawn', 'session_enter'}:
        assert events[-2:] == ['session_closed', 'stdio_closed']


def test_legacy_wait_and_snapshot_remain_after_allowlist_without_early_read(transport):
    root, events, settings, run = transport
    settings['scope'] = None
    run()
    assert 'scoped_snapshot' not in events
    assert events.index('list_tools') < events.index('WaitFor') < events.index('Snapshot')
    assert events.index('Snapshot') < events.index('dispatch_release') < events.index('Click')
    assert (root / 'timing-legacy_snapshot-end.json').is_file()
    assert not (root / 'timing-scoped_snapshot-start.json').exists()
