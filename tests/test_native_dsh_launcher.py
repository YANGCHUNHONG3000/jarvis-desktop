from pathlib import Path

import pytest

from run_jarvis_native_dsh import environment, run


def test_child_environment_excludes_host_credentials_and_user_profiles(tmp_path, monkeypatch):
    for key in ('OPENAI_API_KEY', 'GITHUB_TOKEN', 'DSH_HOME', 'HOME', 'USERPROFILE', 'APPDATA'):
        monkeypatch.setenv(key, 'host-secret-or-profile')
    monkeypatch.setenv('SYSTEMROOT', 'C:\\Windows')
    env = environment(tmp_path, 'local-only')
    assert 'OPENAI_API_KEY' not in env and 'GITHUB_TOKEN' not in env
    assert env['SYSTEMROOT'] == 'C:\\Windows'
    assert env['JARVIS_DSH_LOCAL_TOKEN'] == 'local-only'
    assert env['DSH_TELEMETRY_DISABLED'] == '1'
    for key in ('DSH_HOME', 'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP'):
        assert Path(env[key]).is_relative_to(tmp_path)
    assert Path(env['LOCALAPPDATA']) == tmp_path / 'AppData/Local'
    assert Path(env['APPDATA']) == tmp_path / 'AppData/Roaming'
    assert Path(env['LOCALAPPDATA']).is_dir() and Path(env['APPDATA']).is_dir()
    assert environment(tmp_path, 'second-local-token')['HOME'] == str(tmp_path)


def test_existing_run_is_not_restarted(tmp_path):
    from argparse import Namespace
    workspace, root = tmp_path / 'workspace', tmp_path / 'old-run'
    workspace.mkdir()
    root.mkdir()
    marker = root / 'prior-receipt.json'
    marker.write_text('preserved', encoding='utf-8')
    with pytest.raises(ValueError, match='fresh_run'):
        run(Namespace(workspace=workspace, run_root=root, runtime=tmp_path / 'runtime'))
    assert marker.read_text('utf-8') == 'preserved'
