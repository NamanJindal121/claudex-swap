"""Codex auto-switching: when it switches, when it must not, and what it says."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from claude_swap.codex import CodexError, activity as activity_module, auto, daemon, proxy, views
from claude_swap.codex.activity import Activity
from claude_swap.autoswitch import TickOutcome
from claude_swap.codex.auth import Login
from claude_swap.codex.rank import rank
from claude_swap.settings import AutoSwitchSettings
from claude_swap.usage_store import UsageEntry
from claude_swap.codex.store import Store
from tests.test_codex import chat, invoke, pair, signin, store, used  # noqa: F401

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
    (used(95, 0), used(93, 0), "no-qualifying-candidate"),  # both over their lines, too close
    (used(95, 0), used(86, 0), "no-qualifying-candidate"),  # not better by enough to stay there
    (used(95, 0), {"state": "sign in again"}, "no-candidates"),
    (used(95, 0), {"state": "unavailable", "error": "network", "retryAfter": None}, "no-comparison"),
    ({"state": "sign in again"}, used(0, 0), "active-usage-unknown"),
    ({"state": "unavailable", "error": "network", "retryAfter": None}, used(0, 0), "active-usage-unknown"),
    ({"state": "API key"}, used(0, 0), "active-api-key"),
])
def test_stays_when_no_other_account_is_better(engine, pair, one, two, reason):  # noqa: F811
    assert engine.check(one, two).reason == reason
    assert engine.active() == pair[0].uid


def test_unreadable_active_account_says_why_it_stays(engine):
    event = engine.check({"state": "unavailable", "error": "network", "retryAfter": None}, used(0, 0))
    assert "unavailable; staying until its usage can be read" in event.human()


def days(count):
    return time.time() + count * 86400


@pytest.mark.parametrize("strategy, one, two, result", [
    # Under the line: only the two that use up quota before it resets look around.
    ("best", used(0, 50, reset=days(5)), used(0, 0, reset=days(1)), "below-threshold"),
    ("weekly-first", used(0, 50, reset=days(5)), used(0, 0, reset=days(1)), "below-threshold"),
    ("consume-first", used(0, 50, reset=days(5)), used(0, 50, reset=days(1)), "consume-first"),
    ("consume-first", used(0, 50, reset=days(1)), used(0, 0, reset=days(5)), "already-consuming-soonest"),
    ("consume-first", used(0, 50, reset=days(5)), used(0, 85, reset=days(1)), "already-consuming-soonest"),
    ("consume-first", used(0, 50), used(0, 0, reset=days(1)), "reset-unknown"),
    ("priority-consume-first", used(0, 50, reset=days(5)), used(0, 80, reset=days(1)), "priority"),
    ("priority-consume-first", used(0, 50, reset=days(1)), used(0, 0, reset=days(5)), "already-consuming-priority"),
    # Over it. Priority never lands on an account over its own line.
    ("weekly-first", used(0, 95, reset=days(5)), used(0, 20, reset=days(1)), "proactive"),
    ("best", used(0, 97, reset=days(5)), used(0, 91, reset=days(1)), "proactive"),
    ("priority-consume-first", used(0, 97, reset=days(5)), used(0, 91, reset=days(1)), "no-qualifying-candidate"),
])
def test_strategies(engine, pair, strategy, one, two, result):  # noqa: F811
    event = engine.check(one, two, None, None, strategy=strategy)
    moved = event.kind == "switch"
    assert (event.trigger if moved else event.reason) == result
    assert engine.active() == pair[moved].uid


def test_own_threshold_and_priority_decide(engine, store, pair):  # noqa: F811
    soon, late = used(50, 50, reset=days(1)), used(50, 50, reset=days(5))
    store.edit("1", "threshold", "45")
    assert engine.check(late, used(0, 0), TURN).message.startswith("Waiting to switch to office")
    assert engine.events[0].threshold == 45.0
    store.edit("1", "threshold", None)
    store.edit("2", "priority", "1")
    event = engine.check(soon, late, None, None, strategy="priority-consume-first")
    assert (event.kind, event.trigger) == ("switch", "priority") and engine.active() == pair[1].uid


def rows_of(**accounts):
    """Rows as the engine ranks them: name=(5h %, weekly %, days to the weekly reset)."""
    return [{"number": str(i + 1), "uid": name, "label": name, "workspace": name, "active": i == 0,
             "disabled": False, "running": False, "priority": 0, "usage": {"state": "ok"},
             "entry": UsageEntry(last_good={"windows": [
                 {"usedPercent": five, "seconds": 18000, "resetAt": time.time() + 3600},
                 {"usedPercent": week, "seconds": 604800, "resetAt": days(reset)}]},
                 fetched_at=time.time(), age_s=0.0)}
            for i, (name, (five, week, reset)) in enumerate(accounts.items())]


@pytest.mark.parametrize("strategy, first", [
    ("best", "most-left"), ("weekly-first", "resets-first"), ("consume-first", "resets-first"),
    ("priority-consume-first", "favourite"),
])
def test_order_of_several_accounts(strategy, first):
    rows = rows_of(**{"in-use": (95, 10, 4), "most-left": (0, 5, 6), "resets-first": (0, 40, 1), "favourite": (0, 60, 5)})
    rows[3]["priority"] = 7
    settings = AutoSwitchSettings(strategy=strategy)
    assert rank(rows, settings, "proactive", {})[0]["uid"] == first


def test_does_not_bounce_when_every_account_is_over_its_line(engine, pair):  # noqa: F811
    """Only the account in use gets fuller. Every switch restarts Codex's server, so going
    back must wait until almost nothing is left, even with no cooldown."""
    week = {uid: 92.0 for uid in (pair[0].uid, pair[1].uid)}
    moves = []
    for _ in range(60):
        active = engine.active()
        week[active] = min(100.0, week[active] + 0.25)
        event = engine.check(*(used(0, week[account.uid], reset=days(5)) for account in pair),
                             None, None, cooldown_seconds=0)
        if event.kind == "switch":
            moves.append((event.trigger, 100 - week[active]))
    assert moves[0] == ("proactive", 5.0)
    assert all(left < 1 for _, left in moves[1:]) and len(moves) <= 3


def test_wakes_and_stops_in_the_middle_of_a_wait(engine, pair, monkeypatch):  # noqa: F811
    engine.check(used(100, 0), used(0, 0), TURN)
    ticks = Mock(side_effect=lambda: setattr(engine, "_waiting", True))
    monkeypatch.setattr(engine, "tick", ticks)
    monkeypatch.setattr(auto, "activity", lambda: TURN)
    thread = threading.Thread(target=engine.run)
    thread.start()
    for count in (1, 2):
        while ticks.call_count < count:
            time.sleep(0.01)
        engine.wake() if count == 1 else engine.stop()
    thread.join(5)
    assert not thread.is_alive() and ticks.call_count == 2 and auto.notice() is None
    assert engine.active() == pair[0].uid


def test_stopping_while_codex_answers_prevents_the_switch(engine, pair, monkeypatch):  # noqa: F811
    def answer():
        engine.stop()
        return IDLE

    engine.check(used(100, 0), used(0, 0), TURN)
    monkeypatch.setattr(auto, "activity", answer)
    assert engine.tick() is TickOutcome.NO_ACTION
    assert engine.active() == pair[0].uid
    engine.restart.assert_not_called()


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
    # Nothing waits, so there is nothing to switch now and no reason to ask Codex again soon.
    event = engine.check(used(100, 0), used(0, 0), TURN)
    assert event.human() == f"[dry-run] would wait to switch to office: {TURN.running[0]}"
    assert event.to_json()["dryRun"] and not engine._waiting and auto.notice() is None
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
            return {"thread": {"cwd": "/work", "status": status}}
        assert method == "thread/backgroundTerminals/list"
        return {"data": [{"command": c, "cwd": "/work"} for c in commands], "nextCursor": None}


def test_activity_names_what_a_restart_would_interrupt():
    look = activity_module._look(FakeServer({
        "a": ({"type": "idle"}, []),
        "b": ({"type": "active", "activeFlags": []}, []),
        "c": ({"type": "active", "activeFlags": ["waitingOnApproval"]}, []),
        "d": ({"type": "systemError"}, ["TOKEN=secret npm  run\x1b[2J dev " + "x" * 80]),
    }))
    assert look.replies == ("a reply is still running in /work",
                            "Codex is waiting for your approval in /work")
    assert look.failed == ("/work",)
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


@pytest.mark.parametrize("once", [True, False])
def test_a_signal_to_cswap_auto_reaches_the_codex_engine(
    store, monkeypatch, once,  # noqa: F811
):
    from claude_swap import autoswitch

    invoke(monkeypatch, "config", "set", "codex.autoSwitch", "on")
    monkeypatch.setattr("os.geteuid", lambda: 1000, raising=False)
    codex = Mock()
    monkeypatch.setattr(auto, "CodexAutoSwitch", Mock(return_value=codex))

    def interrupted(self):
        signal.raise_signal(signal.SIGINT)
        codex.stop.assert_called_once_with()
        return autoswitch.TickOutcome.NO_ACTION

    monkeypatch.setattr(autoswitch.AutoSwitchEngine, "tick", interrupted)
    before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        with pytest.raises(SystemExit) as exit_info:
            invoke(monkeypatch, "auto", *(["--once"] if once else []))
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
    assert exit_info.value.code == (130 if once else 0)
    codex.tick.assert_not_called()


def test_codex_auto_runs_without_the_setting(engine, monkeypatch, capsys):
    engine.check(used(10, 0), used(0, 0))
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, "codex", "auto", "--once")
    assert exit_info.value.code == 2
    assert "Codex: no switch: below-threshold (5h 10% < 90%)" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "codex", "auto", "--once", "--threshold", "40", "--strategy", "consume-first")
    assert "consume-first" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "codex", "auto", "--once", "--json", "--threshold", "60", "--weekly-threshold", "97")
    poll = json.loads(capsys.readouterr().out.splitlines()[0])
    assert (poll["event"], poll["threshold"], poll["weeklyThreshold"]) == ("codex-poll", 60.0, 97.0)


def test_passes_over_an_account_that_cannot_be_switched_to(engine, store, pair, monkeypatch):  # noqa: F811
    third = signin(monkeypatch, store, chat("three", "someone"), "third")
    readings = {pair[0].workspace: used(95, 0), pair[1].workspace: used(0, 0), third.workspace: used(5, 0)}
    monkeypatch.setattr(views, "fetch_usage", lambda login: readings[login.workspace])
    monkeypatch.setattr(auto, "activity", lambda: None)
    real = Store._profile_locks

    def broken(self, *uids):
        if pair[1].uid in uids and pair[0].uid in uids:
            raise CodexError("its folder can't be used")
        return real(self, *uids)

    monkeypatch.setattr(Store, "_profile_locks", broken)
    assert engine.tick() is TickOutcome.SWITCHED
    assert engine.active() == third.uid
    assert [event.human() for event in engine.events if event.kind == "error"] == [
        "error: Account-2 (office) can't be switched to: its folder can't be used (will retry)"]


def test_a_failed_restart_does_not_move_on_to_another_account(engine, store, pair, monkeypatch):  # noqa: F811
    signin(monkeypatch, store, chat("three", "someone"), "third")
    readings = {pair[0].workspace: used(95, 0), pair[1].workspace: used(0, 0)}
    monkeypatch.setattr(views, "fetch_usage", lambda login: readings.get(login.workspace, used(5, 0)))
    monkeypatch.setattr(auto, "activity", lambda: IDLE)
    engine.restart.side_effect = CodexError("may be stopped")
    assert engine.tick() is TickOutcome.ERROR
    assert engine.active() == pair[1].uid


@pytest.mark.parametrize("due", [True, False])
def test_a_stopped_engine_changes_nothing(engine, store, pair, monkeypatch, due):  # noqa: F811
    state = {"restart": {"uid": pair[0].uid, "tries": 0}} if due else {}
    (store.root / "autoswitch.json").write_text(json.dumps(state))

    def stopped_meanwhile(_login):
        engine.stop()
        return used(100, 0)

    monkeypatch.setattr(views, "fetch_usage", stopped_meanwhile)
    monkeypatch.setattr(auto, "activity", lambda: IDLE)
    assert engine.tick() is TickOutcome.NO_ACTION
    assert engine.events[-1].reason == "engine-stopped"
    assert engine.active() == pair[0].uid and json.loads((store.root / "autoswitch.json").read_text()) == state
    engine.restart.assert_not_called()


@pytest.mark.parametrize("change", ["switch", "restart"])
def test_an_interrupted_restart_is_finished_by_the_next_start(engine, store, pair, monkeypatch, change):  # noqa: F811
    """Ctrl-C a second time, right after the login was replaced or during the restart."""
    if change == "restart":
        engine.restart.side_effect = KeyboardInterrupt
    else:
        real = Store.switch

        def switch(self, *args, **kwargs):
            real(self, *args, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(Store, "switch", switch)
    with pytest.raises(KeyboardInterrupt):
        engine.check(used(100, 0), used(0, 0), IDLE, IDLE)
    assert engine.active() == pair[1].uid
    assert not engine._changing.locked()
    engine.restart.reset_mock(side_effect=True)
    engine.check(used(100, 0), used(0, 0), IDLE)
    engine.restart.assert_called_once_with(pair[1].uid)


def test_a_closed_pipe_ends_the_loop_but_not_a_switch(engine, pair, monkeypatch):  # noqa: F811
    def closed(_event):
        raise BrokenPipeError(32, "Broken pipe")

    engine._on_event = closed
    monkeypatch.setattr(views, "fetch_usage",
                        lambda login: used(100, 0) if login.workspace == pair[0].workspace else used(0, 0))
    monkeypatch.setattr(auto, "activity", lambda: None)
    worker = threading.Thread(target=engine.run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive() and engine.active() == pair[1].uid


STAND_IN = """
import signal, sys, time
from claude_swap.autoswitch import TickOutcome
from claude_swap.codex import auto, cli, store
def tick(self):
    try:
        with self._change(store.Store()):
            print("switching", flush=True)
            time.sleep(float(sys.argv[1]))
            print("done", flush=True)
            return TickOutcome.SWITCHED
    except auto._Stopped:
        return TickOutcome.NO_ACTION
auto.CodexAutoSwitch.tick = tick
cli.main(["auto", *sys.argv[2:]], "cswap")
"""


@pytest.mark.skipif(sys.platform == "win32", reason="sends a real SIGINT")
@pytest.mark.parametrize("seconds, args, signals, code, says", [
    (4, (), 1, 0, ["done", "Finishing the Codex switch", "stopped"]),
    (2, ("--once",), 1, 0, ["done"]),
    (60, (), 2, 130, ["Finishing the Codex switch", "stopped"]),
    (60, ("--once",), 2, 130, ["stopped"]),
])
def test_the_first_ctrl_c_finishes_a_switch_and_the_second_leaves(store, seconds, args, signals, code, says):  # noqa: F811
    program = subprocess.Popen(
        [sys.executable, "-c", STAND_IN, str(seconds), *args], stdout=subprocess.PIPE, text=True,
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path), PYTHONUNBUFFERED="1"))
    try:
        while "switching" not in program.stdout.readline():
            assert program.poll() is None
        for _ in range(signals):
            program.send_signal(signal.SIGINT)
            time.sleep(2)
        out, _ = program.communicate(timeout=20)
    finally:
        program.kill()
    assert program.returncode == code
    assert all(text in out for text in says) and ("done" in out) == ("done" in says)
