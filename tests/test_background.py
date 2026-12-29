"""Registration tests use temporary files and never invoke a real service manager."""
import os
import plistlib
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claude_swap import background as bg, background_service as service, paths, settings
from claude_swap.exceptions import ConfigError
from tests.test_config_cli import _run
from tests.test_codex import invoke


@pytest.fixture
def manager(temp_home, monkeypatch):
    monkeypatch.setattr("claude_swap.codex.models.available_models", lambda: ["test-model"])
    launch = Mock()
    monkeypatch.setattr(bg, 'register', launch)
    monkeypatch.setattr(bg.shutil, 'which', lambda name: '/bin/codex')
    return launch


def test_auto_ping_toggle(manager, capsys):
    root = paths.get_backup_root()
    assert _run(['set', bg.PING, 'true'], capsys)[0] == 1
    assert not bg.enabled(root)
    manager.assert_not_called()
    assert _run(['set', 'codex.pingModel', 'test-model'], capsys)[0] == 0
    assert _run(['set', bg.PING, 'true'], capsys)[0] == 0
    manager.assert_called_once_with(True)
    assert bg.enabled(root) == {bg.PING}
    assert _run(['unset', 'codex.pingModel'], capsys)[0] == 1
    assert settings.load_codex_settings(root).ping_model == 'test-model'
    assert _run(['set', 'codex.autoSwitch', 'true'], capsys)[0] == 0
    assert bg.enabled(root) == {bg.PING}
    assert _run(['set', bg.CLAUDE, 'true'], capsys)[0] == 0
    assert _run(['set', bg.CODEX, 'true'], capsys)[0] == 0
    manager.reset_mock()
    assert _run(['unset', bg.PING], capsys)[0] == 0
    assert bg.enabled(root) == {bg.CLAUDE, bg.CODEX}
    assert _run(['set', bg.CLAUDE, 'false'], capsys)[0] == 0
    manager.assert_not_called()
    assert _run(['set', bg.CODEX, 'false'], capsys)[0] == 0
    manager.assert_called_once_with(False)


def test_manager_failure(manager, capsys):
    root = paths.get_backup_root()
    manager.side_effect = OSError('no bus')
    assert _run(['set', bg.CLAUDE, 'true'], capsys)[0] == 1
    assert not bg.enabled(root)
    settings.set_setting(root, bg.CLAUDE, 'true')
    assert _run(['set', bg.CLAUDE, 'false'], capsys)[0] == 1
    assert not bg.enabled(root)


def test_manual_config(manager, capsys):
    assert _run(['set', '--foreground-only', bg.PING, 'true'], capsys)[0] == 0
    manager.assert_not_called()
    assert not bg.enabled(paths.get_backup_root())


def test_worker_leaves_other_jobs_running(manager, monkeypatch):
    stops = {}
    def build(key, root, report):
        stopped = stops[key] = threading.Event()
        return lambda: stopped.wait(5), stopped.set
    monkeypatch.setattr(bg, '_engine', build)
    worker = bg.Worker(paths.get_backup_root())
    try:
        worker.reconcile({bg.PING, bg.CODEX})
        original = worker.jobs[bg.CODEX]
        worker.reconcile({bg.CODEX, bg.CLAUDE})
        assert stops[bg.PING].is_set()
        assert not stops[bg.CODEX].is_set() and original == worker.jobs[bg.CODEX]
    finally:
        worker.reconcile(set())
    assert all(stop.is_set() for stop in stops.values())


def test_status_and_clean_stop(manager, monkeypatch, capsys):
    root = paths.get_backup_root()
    settings.set_setting(root, bg.CLAUDE, 'true')
    done = threading.Event()
    monkeypatch.setattr(bg, '_engine', lambda *args: (lambda: done.wait(5), done.set))
    stopping = threading.Event()
    def check(delay):
        invoke(monkeypatch, 'codex', 'ping', '--status')
        assert 'claude.backgroundSwitch: running' in capsys.readouterr().out
        stopping.set()
    monkeypatch.setattr(stopping, 'wait', check)
    bg.Worker(root).run(stopping)
    assert bg.status(root) is None and done.is_set()


@pytest.fixture
def platform(temp_home, monkeypatch):
    calls = Mock(return_value=True)
    monkeypatch.setattr(service, '_run', calls)
    monkeypatch.setattr(service, 'resolve_program', lambda: ['/home/test user/cswap'])
    monkeypatch.setattr(service, 'sys', SimpleNamespace(platform='linux', executable='/app/python.exe', argv=['cswap']))
    monkeypatch.setattr(os, 'getuid', lambda: 123, raising=False)
    monkeypatch.setenv('XDG_CONFIG_HOME', str(temp_home))
    monkeypatch.setenv('CODEX_HOME', str(temp_home / 'codex'))
    monkeypatch.setenv('OPENAI_API_KEY', 'must-not-be-saved')
    return calls


def test_systemd(platform, temp_home):
    service.register(True)
    path = temp_home / 'systemd/user' / service.UNIT
    unit = path.read_text()
    assert 'ExecStart="/home/test user/cswap" "background" "run"' in unit
    assert 'must-not-be-saved' not in unit
    assert 'CODEX_HOME=' in unit
    assert platform.call_args.args == ('systemctl', '--user', 'start', service.UNIT)
    service.register(False)
    assert not path.exists()
    assert platform.call_args.args == ('systemctl', '--user', 'disable', '--now', service.UNIT)
    path.write_text('not ours')
    with pytest.raises(ConfigError):
        service.register(True)
    assert path.read_text() == 'not ours'


def test_systemd_failure(platform, temp_home):
    platform.side_effect = subprocess.TimeoutExpired('systemctl', 30)
    with pytest.raises(subprocess.TimeoutExpired):
        service.register(True)
    assert not (temp_home / 'systemd/user' / service.UNIT).exists()


def test_launch_agent(platform, temp_home):
    service.sys.platform = 'darwin'
    platform.side_effect = lambda *args, **kw: args[1] != 'print'
    service.register(True)
    path = temp_home / 'Library/LaunchAgents' / (service.LABEL + '.plist')
    doc = plistlib.loads(path.read_bytes())
    assert doc['RunAtLoad'] and doc['ProgramArguments'][-2:] == ['background', 'run']
    assert platform.call_args.args[1] == 'bootstrap'
    platform.side_effect = None
    service.register(False)
    assert platform.call_args.args[1] == 'bootout'
    assert not path.exists()


def test_windows(platform):
    service.sys.platform = 'win32'
    service.register(True)
    env = platform.call_args.kwargs['env']
    assert env['CSWAP_ENABLE'] == '1' and 'background run' in env['CSWAP_ARGS']
    assert 'must-not-be-saved' not in env['CSWAP_ARGS']
    service.register(False)
    assert platform.call_args.kwargs['env']['CSWAP_ENABLE'] == '0'
