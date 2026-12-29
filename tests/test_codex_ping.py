"""No real CLI, logins or requests: two synthetic ChatGPT profiles and a clock."""
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from claude_swap import paths
from claude_swap.autoswitch import TickOutcome
from claude_swap.codex import CodexError, ping, views
from claude_swap.exceptions import ConfigError
from claude_swap.settings import load_codex_settings, set_setting, unset_setting
from tests.test_codex import invoke, pair, store, used  # noqa: F401


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    monkeypatch.setattr('claude_swap.codex.models.available_models', lambda: ['small-1.2'])


def test_opt_in(temp_home):
    root = paths.get_backup_root()
    assert not load_codex_settings(root).auto_ping
    for bad in ('--model', 'gpt/model', 'model x'):
        with pytest.raises(ConfigError):
            set_setting(root, 'codex.pingModel', bad)
    set_setting(root, 'codex.autoPing', 'true')
    assert ping.AutoPing(Mock()).tick() == TickOutcome.ERROR
    set_setting(root, 'codex.pingModel', 'small-1.2')
    assert load_codex_settings(root).ping_model == 'small-1.2'
    unset_setting(root, 'codex.pingModel')
    assert load_codex_settings(root).ping_model is None
    assert not load_codex_settings(root).auto_switch


@pytest.fixture
def worker(store, pair, monkeypatch):
    root = paths.get_backup_root()
    set_setting(root, 'codex.pingModel', 'small-1.2')
    set_setting(root, 'codex.autoPing', 'true')
    worker = ping.AutoPing(Mock())
    worker.now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: worker.now)
    monkeypatch.setattr(ping.random, 'randint', lambda low, high: 10)
    worker.reading = used(0, 0)

    def fetch(login):
        return dict(worker.reading, windows=[dict(w, resetAt=w['resetAt'] or worker.now + w['seconds'])
                                             for w in worker.reading['windows']])

    monkeypatch.setattr(views, 'fetch_usage', fetch)
    monkeypatch.setattr(views.proxy, 'ask', lambda *a, **kw: pytest.fail('accessed proxy'))
    worker.child = Mock(pid=os.getpid())
    worker.child.wait.return_value = worker.child.poll.return_value = 0
    worker.launch = Mock(return_value=worker.child)
    # Keep subprocess constants while intercepting just the Codex child.
    monkeypatch.setattr('claude_swap.codex.store.subprocess', Mock(wraps=subprocess, Popen=worker.launch,
                        TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL))
    return worker


@pytest.mark.parametrize('target,active', [('1', True), ('OFFICE', False)])
def test_cli_ping(store, pair, worker, monkeypatch, target, active, capsys):
    before = (store.home / 'auth.json').read_bytes()
    invoke(monkeypatch, 'codex', 'ping', target)
    assert 'clock unconfirmed' in capsys.readouterr().out
    args, opts = worker.launch.call_args
    assert args[0][:3] == ['codex', '--no-daemon', 'exec']
    assert '--ignore-user-config' in args[0] and '--ephemeral' in args[0]
    assert args[0][args[0].index('--model') + 1] == 'small-1.2'
    assert args[0][args[0].index('-c') + 1] == 'model_reasoning_effort="low"'
    assert Path(opts['env']['CODEX_HOME']) == (store.home if active else store.profile(pair[1].uid))
    assert not Path(opts['cwd']).exists()
    assert (store.home / 'auth.json').read_bytes() == before
    assert not any(store.is_running(a.uid) for a in pair)


def test_coalesce_restart_and_claim(store, pair, worker):
    assert worker.tick() == TickOutcome.NO_ACTION
    worker.now += 9
    assert worker.tick() == TickOutcome.NO_ACTION
    worker.now += 1
    second = ping.AutoPing(Mock())
    assert second.tick() == TickOutcome.SWITCHED
    assert worker.launch.call_count == 2
    worker.now += 200
    worker.tick()
    worker.now += 200
    second.tick()
    assert worker.launch.call_count == 2


@pytest.mark.parametrize('kind', ['running', 'blocked', 'missing', 'disabled', 'off', 'manual', 'stale'])
def test_skip_after_delay(store, pair, worker, monkeypatch, kind):
    store.edit('2', 'disable')
    worker.tick()
    if kind == 'running':
        for w in worker.reading['windows']:
            w['resetAt'] = worker.now + w['seconds']  # fixed even though 0% used
    elif kind == 'blocked':
        worker.reading = used(0, 100)
    elif kind == 'missing':
        worker.reading = used(0)
    elif kind == 'disabled':
        store.edit('1', 'disable')
    elif kind == 'off':
        set_setting(paths.get_backup_root(), 'codex.autoPing', 'false')
    elif kind == 'manual':
        ping.manual(store, 'personal')
        worker.launch.reset_mock()
    else:
        monkeypatch.setattr(views, 'fetch_usage', lambda login: {'state': 'unavailable'})
    worker.now += 10
    assert worker.tick() == TickOutcome.NO_ACTION
    worker.launch.assert_not_called()


@pytest.mark.parametrize('usage', [(0, 40), (40, 0)])
def test_one_window_and_dry_run(store, pair, worker, usage, monkeypatch):
    store.edit('personal', 'disable')
    worker.reading = used(*usage)
    worker.tick()
    worker.now += 10
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, 'codex', 'auto', '--ping-only', '--once', '--dry-run')
    assert exc.value.code == 2
    worker.launch.assert_not_called()
    assert worker.tick() == TickOutcome.SWITCHED
    worker.launch.assert_called_once()


def test_timeout_leaves_claim_and_cleans_pid(store, worker, pair):
    store.edit('2', 'disable')
    worker.child.wait.side_effect = [subprocess.TimeoutExpired('codex', 60), -1]
    worker.tick()
    worker.now += 10
    assert worker.tick() == TickOutcome.ERROR
    worker.child.kill.assert_called_once()
    assert not store.is_running(pair[0].uid)
    worker.now += 300
    worker.tick()
    worker.now += 10
    worker.tick()
    worker.launch.assert_called_once()


@pytest.mark.parametrize('delay', [1, 120])
def test_jitter_after_reset(store, worker, monkeypatch, delay):
    store.edit('2', 'disable')
    jitter = Mock(return_value=delay)
    monkeypatch.setattr(ping.random, 'randint', jitter)
    worker.reading = used(100, 30, reset=worker.now + 20)
    worker.tick()
    assert worker.delay == 20
    worker.now += 20
    worker.reading = used(0, 30)
    worker.tick()
    jitter.assert_called_once_with(1, 120)
    worker.now += max(delay, ping.PING_CONFIRM_S) - 1
    worker.tick()
    worker.launch.assert_not_called()
    worker.now += 1
    worker.tick()
    worker.launch.assert_called_once()


def test_second_worker_cannot_reuse_observation(store, worker, pair):
    uid = pair[0].uid
    worker.tick()
    worker.now += 10
    with store.locked():
        state = ping._state(store, uid)
    reading = dict(ping._readings({uid}))[uid]
    due = ping._observe(state, *reading)
    assert due == {'5h', 'weekly'}
    with store.locked():
        ping._save(store, uid, state)
    ping._send(store, uid, 'small-1.2', observed=state, due=due)
    with pytest.raises(CodexError, match='cancelled'):
        ping._send(store, uid, 'small-1.2', observed=state, due=due)
    worker.launch.assert_called_once()


def test_no_model_fallback(store, worker):
    worker.child.wait.return_value = 1
    with pytest.raises(CodexError, match='ping failed'):
        ping.manual(store, 'office')
    worker.launch.assert_called_once()
