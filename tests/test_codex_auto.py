"""Codex auto-switching: when it switches, when it must not, and what it says."""

import json
import time
from unittest.mock import Mock

import pytest

from claude_swap.codex import CodexError, activity as activity_module, auto, daemon, proxy, views
from claude_swap.codex.activity import Activity
from claude_swap.codex.auth import Login
from claude_swap.settings import AutoSwitchSettings
from tests.test_codex import chat, invoke, pair, store, used  # noqa: F401

IDLE = Activity()
TURN = Activity(replies=("a reply is still running in ~/work",))
DEV_SERVER = Activity(commands=("`npm run dev` is still running in ~/work",))


@pytest.fixture
def engine(store, pair, monkeypatch):  # noqa: F811
    """``check(one, two, *activity)`` runs one tick on made-up readings and answers."""
    engine = auto.CodexAutoSwitch(AutoSwitchSettings(), lambda event: engine.events.append(event))
    engine.events, engine.restart = [], Mock()
    monkeypatch.setattr(daemon, "restart", engine.restart)
    monkeypatch.setattr(daemon, "may_be_stale", lambda: True)

    def check(one, two, *answers, **settings):
        readings = {pair[0].workspace: one, pair[1].workspace: two}
        monkeypatch.setattr(views, "fetch_usage", lambda login: readings[login.workspace])
        monkeypatch.setattr(auto, "activity", Mock(side_effect=answers))
        (store.root / "usage.json").unlink(missing_ok=True)
        if settings:
            engine.settings = AutoSwitchSettings(**settings)
        engine.events.clear()
        engine.tick()
        return engine.events[-1]

    engine.check = check
    engine.active = lambda: Login.read(store.home).uid
    return engine


def test_switches_and_restarts_when_idle(engine, pair):  # noqa: F811
    assert engine.check(used(89, 10), used(0, 0)).reason == "below-threshold"
    event = engine.check(used(10, 90), used(0, 79), IDLE, IDLE)
    assert (event.kind, event.trigger, event.to_ref["number"]) == ("switch", "proactive", 2)
    assert engine.active() == pair[1].uid
    engine.restart.assert_called_once_with(pair[1].uid)
    # Straight back only once the cooldown is over, or with nothing left.
    assert engine.check(used(0, 0), used(95, 0)).reason == "cooldown"
    assert engine.check(used(0, 0), used(100, 0), None, None).trigger == "at-limit"
    assert engine.active() == pair[0].uid
    engine.restart.assert_called_once()  # no server was running


@pytest.mark.parametrize("one, two, reason", [
    (used(95, 0), used(90, 0), "no-better-account"),  # over its own line
    (used(95, 0), used(86, 0), "no-better-account"),  # not better by enough to stay there
    (used(95, 0), {"state": "sign in again"}, "no-better-account"),
    (used(95, 0), {"state": "unavailable", "error": "network", "retryAfter": None}, "no-better-account"),
    ({"state": "sign in again"}, used(0, 0), "usage-unavailable"),
    ({"state": "API key"}, used(0, 0), "active-api-key"),
])
def test_stays_when_no_other_account_is_better(engine, pair, one, two, reason):  # noqa: F811
    assert engine.check(one, two).reason == reason
    assert engine.active() == pair[0].uid


def test_waits_for_a_reset_when_all_are_spent(engine):
    assert engine.check(used(100, 0, reset=2000000000), used(0, 100, reset=1900000000)
                        ).earliest_reset_at.startswith("2030-03-17")


@pytest.mark.parametrize("busy, says", [
    (TURN, "a reply is still running in ~/work"),
    (DEV_SERVER, "`npm run dev` is still running in ~/work"),
])
def test_waits_while_codex_is_busy(engine, pair, busy, says):  # noqa: F811
    event = engine.check(used(100, 0), used(0, 0), busy)
    assert event.kind == "waiting" and f"Waiting to switch to office: {says}." in event.human()
    assert engine.active() == pair[0].uid
    engine.restart.assert_not_called()
    note = auto.notice()
    assert says in note["text"] and note["to"] == pair[1].uid and note["stops"] == list(busy.commands)
    engine.check(used(100, 0), used(0, 0), IDLE, IDLE)
    assert engine.active() == pair[1].uid and auto.notice() is None


def test_never_switches_when_the_server_cannot_be_asked(engine, pair):  # noqa: F811
    event = engine.check(used(100, 0), used(0, 0), CodexError("Codex's server didn't say"))
    assert event.kind == "error" and "didn't say" in event.message
    assert engine.active() == pair[0].uid
    engine.restart.assert_not_called()


def test_work_started_after_the_switch_delays_the_restart(engine, pair):  # noqa: F811
    event = engine.check(used(100, 0), used(0, 0), IDLE, TURN)
    assert "Switched to office, but open Codex sessions still use the previous account" in event.message
    engine.restart.assert_not_called()
    engine.check(used(100, 0), used(0, 0), IDLE)
    engine.restart.assert_called_once_with(pair[1].uid)


def test_never_contacts_the_proxy(engine, pair, monkeypatch):  # noqa: F811
    # Every request to a proxy starts by loading its address.
    load = Mock(return_value=None)
    monkeypatch.setattr(proxy, "load", load)
    assert engine.check(used(10, 90), used(0, 0), TURN).kind == "waiting"
    assert engine.check(used(10, 90), used(0, 0), IDLE, IDLE).kind == "switch"
    assert engine.active() == pair[1].uid
    load.assert_not_called()


def test_restarts_only_after_waiting_for_a_renewal(engine, store, pair):  # noqa: F811
    live = store.home / "auth.json"
    live.write_bytes(chat("one", expires=int(time.time()) + 60))
    seen = []
    engine.restart.side_effect = lambda _uid: seen.append(
        ("other_sessions" in json.loads(live.read_bytes()), store.journal.exists()))
    engine.check(used(100, 0), used(0, 0), IDLE, IDLE)
    assert engine.active() == pair[1].uid and seen == [(False, False)]


def test_failed_restart_is_tried_once_more(engine, pair):  # noqa: F811
    engine.restart.side_effect = CodexError("may be stopped")
    assert engine.check(used(100, 0), used(0, 0), IDLE, IDLE).kind == "error"
    assert "may be stopped" in auto.notice()["text"]
    engine.check(used(100, 0), used(0, 0), None)  # the first try left no server
    engine.check(used(100, 0), used(0, 0))
    assert engine.restart.call_count == 2


def test_failed_reply_is_named_after_the_switch(engine):
    failed = Activity(failed=("~/work",))
    event = engine.check(used(100, 0), used(0, 0), failed, failed)
    assert event.kind == "notice" and "~/work had failed and doesn't resume by itself" in event.message
    assert auto.notice()["text"].startswith("Switched to office.")


def test_dry_run_changes_nothing(engine, store, pair):  # noqa: F811
    engine.dry_run = True
    assert engine.check(used(100, 0), used(0, 0), IDLE).dry_run
    assert engine.check(used(100, 0), used(0, 0), TURN).kind == "waiting"
    assert engine.active() == pair[0].uid and auto.notice() is None
    assert not (store.root / "autoswitch.json").exists()


class FakeServer:
    """Answers like Codex 0.179.0, from ``threads``: id → (status, background commands)."""

    def __init__(self, threads):
        self.threads = threads

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def open(self):
        pass

    def call(self, method, threadId=None, **_params):  # noqa: N803
        if method == "thread/loaded/list":
            return {"data": list(self.threads), "nextCursor": None}
        status, commands = self.threads[threadId]
        if method == "thread/read":
            return {"thread": {"cwd": "/srv/work", "status": status}}
        assert method == "thread/backgroundTerminals/list"
        return {"data": [{"command": c, "cwd": "/srv/work"} for c in commands], "nextCursor": None}


def test_activity_names_what_a_restart_would_interrupt():
    look = activity_module._look(FakeServer({
        "a": ({"type": "idle"}, []),
        "b": ({"type": "active", "activeFlags": []}, []),
        "c": ({"type": "active", "activeFlags": ["waitingOnApproval"]}, []),
        "d": ({"type": "systemError"}, ["TOKEN=secret npm  run\x1b[2J dev " + "x" * 80]),
    }))
    assert look.replies == ("a reply is still running in /srv/work",
                            "Codex is waiting for your approval in /srv/work")
    assert look.failed == ("/srv/work",)
    [command] = look.commands
    assert command.startswith("`npm run [2J dev xxx") and "…` is still running" in command


@pytest.mark.parametrize("status", [{"type": "paused"}, {}, None])
def test_unknown_answer_is_never_idle(store, monkeypatch, status):  # noqa: F811
    server = FakeServer({"a": (status, [])})
    monkeypatch.setattr(activity_module, "_no_listener", lambda path: False)
    monkeypatch.setattr(activity_module, "_Server", lambda: server)
    with pytest.raises(CodexError, match="didn't say what it is doing"):
        activity_module.activity()


@pytest.fixture
def claude_engine(monkeypatch):
    """A stand-in for Claude's engine that ticks once and reports nothing to do."""
    from claude_swap import autoswitch

    class Engine:
        def __init__(self, _switcher, _settings, on_event, **_):
            self.emit = on_event

        def tick(self):
            self.emit(autoswitch.NoSwitchEvent(reason="below-threshold"))
            return autoswitch.TickOutcome.NO_ACTION

        def run_loop(self):
            self.tick()
            return 0

    monkeypatch.setattr(autoswitch, "AutoSwitchEngine", Engine)


@pytest.mark.parametrize("args, setting, runs", [
    (["auto"], None, False), (["auto"], "true", True), (["claude", "auto"], "true", False),
])
def test_cswap_auto_includes_codex_only_when_turned_on(
    store, claude_engine, monkeypatch, capsys, args, setting, runs,  # noqa: F811
):
    if setting:
        invoke(monkeypatch, "config", "set", "codex.autoSwitch", setting)
        capsys.readouterr()
    monkeypatch.setattr("os.geteuid", lambda: 1000, raising=False)
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, *args, "--once", "--json")
    assert exit_info.value.code == 2  # always Claude's outcome
    kinds = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert kinds == ["no-switch"] + (["codex-no-switch"] if runs else [])


def test_codex_auto_runs_without_the_setting(engine, monkeypatch, capsys):
    engine.check(used(10, 0), used(0, 0))
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, "codex", "auto", "--once")
    assert exit_info.value.code == 2
    assert "Codex: no switch: below-threshold (5h 10% < 90%)" in capsys.readouterr().out
