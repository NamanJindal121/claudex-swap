"""Ping event persistence and read-only CLI views; no live Codex requests."""
import subprocess

import pytest

from claude_swap.codex import CodexError, ping, ping_history as history, views
from tests.test_codex import invoke, pair, store, used  # noqa: F401
from tests.test_codex_ping import catalog, worker  # noqa: F401


def test_status_and_history(store, pair, worker, monkeypatch, capsys):
    worker.tick()
    worker.now += 10
    worker.tick()
    worker.now += 1
    ping.manual(store, 'office')
    worker.launch.reset_mock()
    monkeypatch.setattr(ping, 'snapshot', lambda **kw: pytest.fail('fetched usage'))
    invoke(monkeypatch, 'codex', 'ping', '--status')
    output = capsys.readouterr().out
    assert output.count('Last successful ping:') == 2
    assert '5h + weekly · small-1.2' in output and 'manual · small-1.2' in output
    assert '5h estimated reset:' in output
    invoke(monkeypatch, 'codex', 'ping', '--history', 'office')
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and 'manual' in lines[0] and '5h + weekly' in lines[1]
    assert all('Account 2' in line for line in lines)
    invoke(monkeypatch, 'codex', 'ping', '--history', '--limit', '1')
    assert 'manual' in capsys.readouterr().out
    invoke(monkeypatch, 'codex', 'ping', '--history', '1')
    assert 'Account 1' in capsys.readouterr().out
    worker.launch.assert_not_called()


@pytest.mark.parametrize('reason', ['quota exhausted', 'window active', 'usage unavailable'])
def test_only_pending_skips(store, pair, worker, monkeypatch, reason):
    worker.tick()
    worker.now += 10
    if reason == 'usage unavailable':
        monkeypatch.setattr(views, 'fetch_usage', lambda login: {'state': 'unavailable'})
    else:
        worker.reading = used(100 if reason == 'quota exhausted' else 1, 1)
    worker.tick()
    worker.now += 200
    worker.tick()
    rows = history.read(store, pair[0].uid)
    assert len(rows) == 1 and rows[0]['reason'] == reason and rows[0]['outcome'] == 'skipped'
    worker.launch.assert_not_called()


def test_failure_and_timeout_preserve_last_success(store, pair, worker):
    ping.manual(store, '1')
    worker.child.wait.return_value = 1
    with pytest.raises(CodexError):
        ping.manual(store, '1')
    worker.child.wait.side_effect = [subprocess.TimeoutExpired('codex', 60), -1]
    with pytest.raises(subprocess.TimeoutExpired):
        ping.manual(store, '1')
    assert [e['outcome'] for e in history.read(store, pair[0].uid)] == ['success', 'failed', 'timeout']
    text = history.render(store, summary=True)
    assert 'success · manual' in text and 'timeout · manual' in text


def test_history_bounded_and_private(store, pair, worker, monkeypatch):
    monkeypatch.setattr(history, 'LIMIT', 2)
    for _ in range(3):
        ping.manual(store, '1')
        worker.now += 1
    events = history.read(store, pair[0].uid)
    assert len(events) == 2 and events[0]['at'] == worker.now - 2
    assert set(events[0]) == {'at', 'model', 'trigger', 'outcome', 'reason'}
    assert history.render(store, target='2') == 'No ping events recorded.'


def test_corrupt_history_does_not_retry_or_discard_claim(store, pair, worker):
    path = store.profile(pair[0].uid) / 'ping-history.json'
    path.write_text('{')
    store.edit('office', 'disable')
    worker.tick()
    worker.now += 10
    worker.tick()
    worker.now += 300
    worker.tick()
    assert 'Cannot read ping history' in history.render(store)
    assert path.read_text() == '{'
    worker.launch.assert_called_once()


def test_preview_does_not_log(store, worker):
    worker.dry_run = True
    worker.tick()
    worker.now += 10
    worker.tick()
    assert history.render(store) == 'No ping events recorded.'
    worker.launch.assert_not_called()
