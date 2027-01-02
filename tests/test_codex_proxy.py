"""The Codex proxy, against a stand-in for its plugin on this machine."""

import asyncio
import contextlib
import getpass
import http.server
import io
import json
import os
import sys
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from claude_swap import cli
from claude_swap.codex import CodexError, proxy, views
from tests.test_codex import invoke, pair, store, used  # noqa: F401
from tests.test_tui import FakeSwitcher, make_account, make_app, settle, toasts


NO_AUTO = {"auto": None, "lastAutoSwitch": None}  # a plugin older than v0.2.0, or no answer


class PluginStandIn:
    """Answers on this machine as the ``account-switch`` plugin of a CLIProxyAPI
    proxy, for made-up accounts."""

    KEY = "stand-in-key"

    def __init__(self) -> None:
        self.accounts: list[dict] = []
        self.selected: str | None = None
        self.auto: bool | None = None  # None: an older plugin, without the route and the fields
        self.last_move: dict | None = None
        self.requests: list[tuple[str, str | None]] = []  # path and Authorization
        self.reply: tuple[int, dict, bytes] | None = None  # status, headers and body for every request
        self.hold: threading.Event | None = None  # answers wait for it
        self.received = threading.Event()
        self.after_switch = None  # error after committing the selection
        stand_in = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                stand_in.answer(self)

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def add(self, id: str, account_id: str, email: str = "same@example.test", **more) -> None:
        self.accounts.append({"id": id, "email": email, "accountId": account_id, "plan": "plus",
                              "status": "ok", "retryAt": None, **more})

    def answer(self, request) -> None:
        self.requests.append((request.path, request.headers.get("Authorization")))
        selected, auto = self.selected, self.auto
        hold = self.hold
        self.received.set()
        if hold:
            hold.wait(10)
        status, headers, body = 200, {}, None
        action, _, wanted = request.path.removeprefix("/v0/resource/plugins/account-switch/").partition("?account=")
        if self.reply:
            status, headers, body = self.reply
        elif request.headers.get("Authorization") != f"Bearer {self.KEY}":
            status, body = 401, b'{"error":"wrong key"}'
        elif action == "select":
            selected = urllib.parse.unquote(wanted)
            if selected not in [a["id"] for a in self.accounts]:
                status, body = 404, b'{"error":"unknown account"}'
            else:
                self.selected = selected
                if self.after_switch == "timeout":
                    self.hold = threading.Event()
                    self.hold.wait(3)
                elif self.after_switch == "5xx":
                    status, body = 503, b'{"error":"unavailable"}'
                elif self.after_switch == "disconnect":
                    request.close_connection = True
                    return
        elif action.startswith("auto") and self.auto is None:
            status, body = 404, b""
        elif action.startswith("auto"):
            auto = self.auto = action == "auto?enabled=true"
            if self.after_switch == "5xx":
                status, body = 503, b'{"error":"unavailable"}'
        if body is None:
            more = {} if auto is None else {"auto": auto, "lastAutoSwitch": self.last_move}
            body = json.dumps({"schemaVersion": 1, "selected": selected, "accounts": self.accounts, **more}).encode()
        with contextlib.suppress(OSError):  # the client may have stopped waiting
            request.send_response(status)
            for name, value in {"Content-Length": str(len(body)), **headers}.items():
                request.send_header(name, value)
            request.end_headers()
            request.wfile.write(body)


@pytest.fixture
def plugin(monkeypatch):
    from claude_swap.codex import proxy

    monkeypatch.setattr(proxy, "_last", None)
    stand_in = PluginStandIn()
    yield stand_in
    if stand_in.hold:
        stand_in.hold.set()
    stand_in.server.shutdown()
    stand_in.server.server_close()


@pytest.fixture
def set_up(store, pair, plugin, monkeypatch):
    """Slot 1 "personal" (in use here) and slot 2 "office", both on the proxy, which uses 2."""
    monkeypatch.setattr(views, "fetch_usage", lambda login: used(10, 20))
    plugin.add("a", "one")
    plugin.add("b", "two")
    plugin.selected = "b"
    proxy.save(store.root, proxy.Proxy.at(plugin.address, plugin.KEY))
    return plugin


def typed(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def run(monkeypatch, capsys, *args, fails=False):
    """What ``cswap codex proxy`` prints. The key is never in it."""
    if fails:
        with pytest.raises(SystemExit) as stop:
            invoke(monkeypatch, "codex", "proxy", *args)
        assert stop.value.code == 1
    else:
        invoke(monkeypatch, "codex", "proxy", *args)
    out, err = capsys.readouterr()
    assert "stand-in-key" not in out + err
    return err if fails else out


def marks():
    return [(row["onProxy"], row["proxyActive"]) for row in views.snapshot()["accounts"]]


def test_without_setup_nothing_changes(store, pair, plugin, monkeypatch, capsys):
    monkeypatch.setattr(views, "fetch_usage", lambda login: used(10, 20))
    view = views.snapshot()
    assert set(view) == {"schemaVersion", "activeAccountNumber", "accounts"}
    assert not {"onProxy", "proxyActive"} & set(view["accounts"][0])
    assert "proxy" not in views.text(views.snapshot(internal=True)).lower()
    for args in ((), ("1",)):
        assert "cswap codex proxy --setup" in run(monkeypatch, capsys, *args, fails=True)
    assert "No proxy was set up" in run(monkeypatch, capsys, "--off")
    assert plugin.requests == []


def test_setup_tests_the_key_before_saving_it(store, pair, plugin, monkeypatch, capsys):
    plugin.add("b", "two", status="limited", retryAt="2099-01-01T00:00:00Z")
    plugin.add("x", "three", "other@example.test", status="signed-out")
    plugin.selected = "b"
    typed(monkeypatch, "wrong\n")
    assert "refused its key" in run(monkeypatch, capsys, "--setup", plugin.address, fails=True)
    assert proxy.load(store.root) is None

    typed(monkeypatch, plugin.KEY + "\n")
    out = run(monkeypatch, capsys, "--setup", plugin.address + "/")
    assert "  2: office (same@example.test) (in use) · Plus · at its limit until " in out
    assert "  -: other@example.test · Plus · signed out on the proxy · only on the proxy" in out
    saved = store.root / "proxy.json"
    assert json.loads(saved.read_text()) == {"address": plugin.address, "key": plugin.KEY}
    if os.name != "nt":
        assert saved.stat().st_mode & 0o077 == 0
    assert plugin.KEY not in repr(proxy.load(store.root))

    assert "forgotten" in run(monkeypatch, capsys, "--off")
    assert not saved.exists()


@pytest.mark.parametrize("address, says", [
    ("http://proxy.example.com", "unprotected"),
    ("http://localhost.example.com", "unprotected"),
    ("proxy.example.com", "starting with https"),
    ("ftp://localhost", "starting with https"),
    ("https://", "starting with https"),
    ("https://proxy.example.com:port", "starting with https"),
    ("https://proxy.example.com/a b", "starting with https"),
    ("", "starting with https"),
    ("https://me:pass@proxy.example.com", "plain address"),
    ("https://proxy.example.com/?key=1", "plain address"),
])
def test_setup_refuses_addresses_the_key_is_not_safe_with(store, monkeypatch, capsys, address, says):
    monkeypatch.setattr(proxy.Proxy, "_get", lambda *args: pytest.fail("sent a request"))
    typed(monkeypatch, "stand-in-key")
    assert says in run(monkeypatch, capsys, "--setup", address, fails=True)
    assert not (store.root / "proxy.json").exists()


def test_list_marks_the_account_the_proxy_uses(store, set_up):
    set_up.add("x", "three", "other@example.test")
    view = views.snapshot()
    assert view["proxy"] == {"state": "ok", "selected": "2", "selectedOnlyOnProxy": False, **NO_AUTO}
    assert marks() == [(True, False), (True, True)]
    assert not {"proxyNote", "proxyOnly"} & set(view)
    lines = views.text(views.snapshot(internal=True)).splitlines()
    assert [line for line in lines if "proxy" in line] == [
        "  2: office (same@example.test) [two] (proxy)",
        "  -: other@example.test  · only on the proxy",
    ]
    set_up.selected = "x"
    view = views.snapshot()
    assert view["proxy"] == {"state": "ok", "selected": None, "selectedOnlyOnProxy": True, **NO_AUTO}
    assert marks() == [(True, False), (True, False)]
    assert "  -: other@example.test (proxy)" in views.text(views.snapshot(internal=True))


@pytest.mark.parametrize("email, account_id", [
    ("same@example.test", "another"), ("colleague@example.test", "two"),
    ("same@example.test", ""), ("", "two"), (None, "two"), ("same@example.test", None),
])
def test_an_account_matches_by_email_and_account_id_together(store, set_up, email, account_id):
    set_up.accounts[1].update(email=email, accountId=account_id)
    assert marks() == [(True, False), (False, False)]
    view = views.snapshot(internal=True)
    assert [a["email"] for a in view["proxyOnly"]] == [email or "ChatGPT"]


@pytest.mark.parametrize("name", ["1", "PERSONAL"])
def test_switching_the_proxy_leaves_this_computer_alone(store, set_up, monkeypatch, capsys, name):
    before = (store.home / "auth.json").read_bytes()
    views.snapshot(reuse_s=60)
    assert "now uses Codex Account-1 (personal)" in run(monkeypatch, capsys, name)
    assert set_up.selected == "a"
    # A list that may reuse an answer has the new one.
    assert views.snapshot(reuse_s=60)["proxy"]["selected"] == "1"
    del set_up.requests[:]
    assert "already uses Codex Account-1 (personal)" in run(monkeypatch, capsys, name)
    assert not any("select" in path for path, _ in set_up.requests)
    assert (store.home / "auth.json").read_bytes() == before


def test_naming_an_account_the_proxy_can_or_cannot_use(store, set_up, monkeypatch, capsys):
    set_up.add("id with/odd&signs", "three", "other@example.test")
    assert "now uses other@example.test" in run(monkeypatch, capsys, "Other@example.test")
    assert set_up.selected == "id with/odd&signs"
    assert "Multiple" in run(monkeypatch, capsys, "same@example.test", fails=True)
    assert "Unknown" in run(monkeypatch, capsys, "nobody", fails=True)
    del set_up.accounts[1]
    says = run(monkeypatch, capsys, "2", fails=True)
    assert "Codex Account-2 (office) isn't on the proxy" in says
    assert set_up.selected == "id with/odd&signs"


def test_a_redirect_never_gets_the_key(store, set_up, monkeypatch, capsys):
    elsewhere = PluginStandIn()
    try:
        set_up.reply = 302, {"Location": elsewhere.address + "/v0/resource/plugins/account-switch/accounts"}, b""
        assert "on to another address" in run(monkeypatch, capsys, fails=True)
        assert elsewhere.requests == []
    finally:
        elsewhere.server.shutdown()
        elsewhere.server.server_close()


def test_a_web_proxy_never_sees_a_request_to_this_machine(set_up, monkeypatch):
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    assert views.snapshot()["proxy"]["state"] == "ok"
    assert set_up.requests == [
        ("/v0/resource/plugins/account-switch/accounts", f"Bearer {set_up.KEY}")]


@pytest.mark.parametrize("reply, says", [
    ((404, {}, b"not found"), "no account-switch plugin"),
    ((500, {}, b""), "HTTP 500"),
    ((500, {}, b'{"error":"bad key stand-in-key"}'), "bad key …"),
    ((500, {}, b'{"error":"\\u001b[2J"}'), "HTTP 500"),
    ((200, {}, b"<html>"), "can't be read"),
    ((200, {}, b"[]"), "another version of cswap"),
    ((200, {}, b'{"schemaVersion":2,"selected":null,"accounts":[]}'), "another version of cswap"),
])
def test_other_answers_are_named(set_up, monkeypatch, capsys, reply, says):
    set_up.reply = reply
    assert says in run(monkeypatch, capsys, fails=True)
    assert views.snapshot()["proxy"] == {"state": "unreachable", "selected": None, "selectedOnlyOnProxy": False, **NO_AUTO}


@pytest.mark.parametrize("problem, state, note", [
    ("key", "refused", "refused its key"), ("gone", "unreachable", "can't be reached"),
    ("file", "unreachable", "Cannot read the saved proxy"),
])
def test_a_list_says_in_one_line_why_the_mark_is_missing(store, set_up, problem, state, note):
    if problem == "key":
        proxy.save(store.root, proxy.Proxy.at(set_up.address, "old"))
    elif problem == "gone":
        set_up.server.shutdown()
        set_up.server.server_close()
    else:
        (store.root / "proxy.json").write_text("{")
    view = views.snapshot()
    assert view["proxy"] == {"state": state, "selected": None, "selectedOnlyOnProxy": False, **NO_AUTO}
    assert marks() == [(None, None)] * 2
    lines = views.text(views.snapshot(internal=True)).splitlines()
    assert [note in line for line in lines].count(True) == 1 and "(proxy)" not in "".join(lines)


def test_a_slow_proxy_holds_a_list_up_only_for_a_moment(set_up, monkeypatch):
    # Simulate a DNS lookup that outlasts the socket timeout.
    original = proxy.Proxy.accounts
    monkeypatch.setattr(proxy.Proxy, "accounts", lambda self, timeout: original(self, 8))
    monkeypatch.setattr(proxy, "WAIT_S", 0.3)
    set_up.hold = threading.Event()
    began = time.monotonic()
    view = views.snapshot(reuse_s=60)
    assert time.monotonic() - began < 3
    assert view["proxy"]["state"] == "unreachable"
    assert view["accounts"][0]["usage"]["state"] == "ok"


def test_answers_are_reused_only_where_a_list_repeats(set_up):
    for _ in range(3):
        views.snapshot(reuse_s=60)
    assert len(set_up.requests) == 1
    views.snapshot()
    assert len(set_up.requests) == 2
    views.snapshot(status=True)
    views.snapshot(ask_proxy=False)
    assert len(set_up.requests) == 2


def test_a_list_asked_for_before_a_switch_does_not_undo_its_mark(store, set_up, monkeypatch):
    remote = proxy.load(store.root)
    set_up.hold = threading.Event()
    question = proxy.Question(remote, reuse=True)
    assert set_up.received.wait(5)
    held, set_up.hold = set_up.hold, None
    remote.use(lambda there: there.accounts[0])
    held.set()
    question._thread.join(5)
    assert question.answer().accounts.selected == "a"
    assert views.snapshot(reuse_s=60)["proxy"]["selected"] == "1"


@pytest.mark.parametrize("failure", ["disconnect", "timeout", "5xx"])
def test_a_switch_without_an_answer_is_not_called_failed_or_done(store, set_up, monkeypatch, capsys, failure):
    assert views.snapshot(reuse_s=60)["proxy"]["selected"] == "2"
    outstanding = proxy.ask(store.root, reuse=True)
    set_up.after_switch = failure
    monkeypatch.setattr(proxy, "_PATIENT_S", 0.25)
    assert "didn't confirm" in run(monkeypatch, capsys, "1", fails=True)
    if set_up.hold:
        set_up.hold.set()
    assert outstanding().state == "unreachable"
    assert set_up.selected == "a"
    assert views.snapshot(reuse_s=60)["proxy"]["selected"] == "1"  # asked again


def test_choosing_an_account_for_this_computer_asks_no_proxy(set_up, monkeypatch, capsys):
    invoke(monkeypatch, "codex", "switch", "--strategy", "best", "--json")
    assert set_up.requests == []


@pytest.mark.parametrize("args", [("1", "--off"), ("--off", "--setup", "https://proxy.example.com")])
def test_only_one_thing_at_a_time(store, monkeypatch, args):
    with pytest.raises(SystemExit) as stop:
        invoke(monkeypatch, "codex", "proxy", *args)
    assert stop.value.code == 2


# --- the proxy's own switching -------------------------------------------------


def test_automatic_switching_is_turned_on_and_off(store, set_up, monkeypatch, capsys):
    set_up.auto = False
    login = (store.home / "auth.json").read_bytes()
    assert "Automatic switching on the proxy is off" in run(monkeypatch, capsys)
    out = run(monkeypatch, capsys, "--auto", "on")
    assert "is now on" in out and "until you turn it off" in out and set_up.auto is True
    del set_up.requests[:]
    assert "is already on" in run(monkeypatch, capsys, "--auto", "on")
    assert [path.rpartition("/")[2] for path, _ in set_up.requests] == ["accounts"]
    assert "is now off" in run(monkeypatch, capsys, "--auto", "off") and set_up.auto is False
    assert (store.home / "auth.json").read_bytes() == login


def test_automatic_switching_needs_a_proxy_and_a_new_plugin(store, set_up, monkeypatch, capsys):
    assert "Update it to v0.2.0" in run(monkeypatch, capsys, "--auto", "on", fails=True)
    assert "Update it to v0.2.0" in run(monkeypatch, capsys)
    assert not any("auto?" in path for path, _ in set_up.requests)
    # The list doesn't repeat it every time.
    assert "v0.2.0" not in views.text(views.snapshot(internal=True))
    proxy.forget(store.root)
    assert "No proxy is set up" in run(monkeypatch, capsys, "--auto", "on", fails=True)


def test_an_unconfirmed_change_is_not_called_done(set_up, monkeypatch, capsys):
    set_up.auto, set_up.after_switch = False, "5xx"
    assert "didn't confirm the change" in run(monkeypatch, capsys, "--auto", "on", fails=True)
    assert "is on" in run(monkeypatch, capsys)


MOVE = {"from": "a", "to": "b", "at": "2026-12-01T10:00:00Z", "reason": "limited"}


@pytest.mark.parametrize("move, says, numbers", [
    (MOVE, "It moved from personal, which was at its limit, to office at Dec 1 ", ("1", "2")),
    (MOVE | {"reason": "signed-out"}, "which was signed out", ("1", "2")),
    (MOVE | {"from": "gone"}, "moved from a login that was removed, which was at its limit, to office", (None, "2")),
    (MOVE | {"at": None, "reason": "new"}, "It moved from personal to office", ("1", "2")),
])
def test_the_last_automatic_move_is_shown(set_up, monkeypatch, capsys, move, says, numbers):
    set_up.auto, set_up.last_move = True, move
    view = views.snapshot(internal=True)
    shown = view["proxy"]["lastAutoSwitch"]
    assert view["proxy"]["auto"] is True and (shown["from"], shown["to"]) == numbers
    assert (shown["at"], shown["reason"]) == (move["at"], move["reason"])
    assert says in views.text(view) and says in run(monkeypatch, capsys)
    # A choice made since then has nothing to do with it.
    set_up.selected = "a"
    assert "moved from" not in run(monkeypatch, capsys)


@pytest.mark.parametrize("move", ["x", {}, {"from": 3, "to": ["b"], "at": {}, "reason": "\x1b[31m"}])
def test_an_odd_move_does_not_hide_the_accounts(set_up, move):
    set_up.auto, set_up.last_move = True, move
    view = views.snapshot(internal=True)
    assert view["proxy"]["state"] == "ok" and view["proxy"]["selected"] == "2"
    assert "\x1b[31m" not in json.dumps(view["proxy"]) and "moved from" not in view["proxyAuto"]


def test_automatic_switching_waits_for_a_first_choice(set_up, monkeypatch, capsys):
    set_up.auto, set_up.selected = False, None
    assert "does nothing until you choose an account" in run(monkeypatch, capsys, "--auto", "on")
    assert "does nothing until you choose an account" in run(monkeypatch, capsys)


@pytest.mark.parametrize("auto, status, warns", [
    (True, "limited", "at its limit"), (True, "signed-out", "signed out"), (True, "disabled", "is disabled"),
    (True, "paused", None), (True, "ok", None), (False, "limited", None),
])
def test_choosing_an_account_the_proxy_will_leave_again(set_up, monkeypatch, capsys, auto, status, warns):
    set_up.auto = auto
    set_up.accounts[0]["status"] = status
    out = run(monkeypatch, capsys, "1")
    assert "now uses Codex Account-1" in out
    assert ("moves on with its next request" in out) == bool(warns) and (warns or "") in out


def test_a_paused_login_is_not_called_limited(set_up, monkeypatch, capsys):
    set_up.accounts[1].update(status="paused", retryAt="2099-01-01T00:00:00Z")
    out = run(monkeypatch, capsys)
    assert "paused after an error until" in out and "limit" not in out


def test_an_older_answer_does_not_replace_a_change(store, set_up, monkeypatch):
    # Windows' clock can stand still for 16 ms.
    monkeypatch.setattr(proxy.time, "monotonic", lambda: 100.0)
    set_up.auto, set_up.hold = True, threading.Event()
    older = proxy.ask(store.root, reuse=False)
    assert set_up.received.wait(5)
    hold, set_up.hold = set_up.hold, None
    proxy.load(store.root).set_auto(False)
    hold.set()
    assert older().accounts.auto is False
    assert proxy.ask(store.root, reuse=True)().accounts.auto is False


# --- dashboard ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refresh_under_way_does_not_undo_a_change(store, set_up, tmp_path, monkeypatch):
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(110, 50)) as pilot:
        await settle(pilot)
        snapshot, asked, finish = views.snapshot, threading.Event(), threading.Event()

        def slow(**options):
            view = snapshot(**options)
            asked.set()
            finish.wait(10)
            return view

        monkeypatch.setattr(views, "snapshot", slow)
        app.request_refresh()
        assert await asyncio.to_thread(asked.wait, 5)
        app.do_switch_proxy(row=app.codex_view["accounts"][0])
        while app.busy:
            await pilot.pause(0.01)
        assert [row["proxyActive"] for row in app.codex_view["accounts"]] == [True, False]
        finish.set()
        await settle(pilot)
        assert [row["proxyActive"] for row in app.codex_view["accounts"]] == [True, False]


@pytest.mark.asyncio
async def test_the_auto_switch_page_controls_the_proxy(store, set_up, tmp_path, monkeypatch):
    from textual.widgets import Static

    monkeypatch.setattr("claude_swap.tui.autoview.AutoSwitchEngine", Mock())
    monkeypatch.setattr("claude_swap.tui.codexauto.CodexAutoSwitch", Mock())
    set_up.auto, set_up.last_move = False, MOVE
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))

    def said(selector):
        return str(app.screen.query_one(selector, Static).render())

    async with app.run_test(size=(110, 50)) as pilot:
        await settle(pilot)
        assert "Automatic switching" not in said("#accounts-panel")
        await pilot.press("g")
        await settle(pilot)
        assert said("#proxy-badge").strip() == "OFF" and "stays when you leave" in said("#proxy-summary")
        await pilot.press("p")
        await pilot.pause()
        assert "stays on when you leave this page" in said(".modal-body")
        await pilot.press("n")
        await settle(pilot)
        assert set_up.auto is False
        await pilot.press("p", "y")
        await settle(pilot)
        await settle(pilot)
        assert set_up.auto is True and said("#proxy-badge").strip() == "ON"
        assert said("#proxy-text").startswith("It moved from personal")
        await pilot.press("escape")
        await settle(pilot)
        assert set_up.auto is True and "Automatic switching on the proxy is on" in said("#accounts-panel")
        await pilot.press("g")
        await settle(pilot)
        await pilot.press("p")
        await settle(pilot)
        await settle(pilot)
        assert set_up.auto is False and said("#proxy-badge").strip() == "OFF"
        set_up.auto = None
        app.request_refresh(full=True)
        await settle(pilot)
        await pilot.press("p")
        await settle(pilot)
        assert "Update it to v0.2.0" in said("#proxy-text") and "v0.2.0" in toasts(app)[-1][0]


@pytest.mark.asyncio
async def test_the_auto_switch_page_has_no_proxy_row_without_one(store, pair, tmp_path, monkeypatch):
    monkeypatch.setattr("claude_swap.tui.autoview.AutoSwitchEngine", Mock())
    monkeypatch.setattr("claude_swap.tui.codexauto.CodexAutoSwitch", Mock())
    monkeypatch.setattr(views, "fetch_usage", lambda login: used(10, 20))
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(110, 50)) as pilot:
        await settle(pilot)
        await pilot.press("g")
        await settle(pilot)
        assert not app.screen.query_one("#proxy-auto").display and "p" not in app.screen.active_bindings


def shown(app):
    """The first line of every account on the open list."""
    from claude_swap.tui.widgets import AccountCard, ProxyLine

    return [card.render().plain.splitlines()[0].strip() for card in app.screen.query("AccountCard, ProxyLine")
            if isinstance(card, (AccountCard, ProxyLine))]


def offered(app):
    enabled = any(active.binding.action == "use_on_proxy" and active.enabled
                  for active in app.screen.active_bindings.values())
    assert enabled == any(key.key == "p" for key in app.screen.query("FooterKey"))
    return enabled


async def highlight(pilot, key):
    from textual.widgets import ListView

    screen = pilot.app.screen
    screen.query_one("#accounts", ListView).index = next(
        i for i, number in enumerate(screen._numbers) if number.startswith(key))
    await pilot.pause()


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["switch", "watch"])
async def test_p_switches_the_proxy_and_stays_on_the_page(store, pair, set_up, tmp_path, page):
    set_up.add("x", "three", "other@example.test")
    login = (store.home / "auth.json").read_bytes()
    app = make_app(FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await settle(pilot)
        await pilot.press(*("s" if page == "switch" else "ws"))
        await settle(pilot)
        screen = app.screen
        assert "● proxy" in shown(app)[3] and "● proxy" not in shown(app)[2]
        assert shown(app)[4] == "-  other@example.test   only on the proxy"
        assert not offered(app)  # a Claude account
        await pilot.press("p")
        await settle(pilot)
        assert set_up.selected == "b" and toasts(app) == []

        await highlight(pilot, "codex:" + pair[0].uid)
        assert offered(app)
        await pilot.press("p")
        await settle(pilot)
        await settle(pilot)
        assert set_up.selected == "a" and app.screen is screen
        assert toasts(app)[-1][0] == "The proxy now uses Codex Account-1 (personal)."
        assert "● active   ● proxy" in shown(app)[2] and "● proxy" not in shown(app)[3]
        await pilot.press("p")
        await settle(pilot)
        assert toasts(app)[-1][0] == "The proxy already uses Codex Account-1 (personal)."

        await highlight(pilot, "proxy:x")
        await pilot.press("enter")
        await settle(pilot)
        assert "no login on this computer" in toasts(app)[-1][0] and "cswap codex login" in toasts(app)[-1][0]
        assert app.screen is screen and set_up.selected == "a"
        await pilot.press("p")
        await settle(pilot)
        await settle(pilot)
        assert set_up.selected == "x" and "● proxy" in shown(app)[4]
    assert (store.home / "auth.json").read_bytes() == login


@pytest.mark.asyncio
@pytest.mark.parametrize("problem, says", [
    ("gone", "can't be reached"), ("key", "refused its key"), ("missing", "isn't on the proxy"),
])
async def test_a_failed_proxy_switch_says_why_and_moves_no_mark(store, pair, set_up, tmp_path, problem, says):
    from textual.widgets import Static

    app = make_app(FakeSwitcher([make_account(1, active=True), make_account(2)], tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        if problem == "gone":
            set_up.server.shutdown()
            set_up.server.server_close()
        elif problem == "key":
            set_up.reply = 401, {}, b'{"error":"wrong key"}'
        else:
            del set_up.accounts[0]
        await highlight(pilot, "codex:" + pair[0].uid)
        await pilot.press("p")
        await settle(pilot)
        said = " ".join(str(part.render()) for part in app.screen.query(Static))
        assert "Switch the proxy" in said and says in said
        await pilot.press("escape")
        await settle(pilot)
        assert "● proxy" in shown(app)[3] and "● proxy" not in shown(app)[2]
    assert set_up.selected == "b"


@pytest.mark.asyncio
async def test_the_dashboard_shows_the_proxy_and_offers_no_key_without_one(store, set_up, tmp_path):
    from claude_swap.tui.widgets import AccountsPanel

    async def panel():
        app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
        async with app.run_test(size=(100, 50)) as pilot:
            await settle(pilot)
            text = app.screen.query_one(AccountsPanel).render().plain
            await pilot.press("s")
            await settle(pilot)
            await highlight(pilot, "codex:")
            return text, offered(app)

    text, key = await panel()
    assert key and "● proxy" in text.split("office")[1]
    set_up.selected = None
    set_up.accounts = []
    proxy.forget(store.root)
    text, key = await panel()
    assert not key and "proxy" not in text


def test_email_cannot_choose_a_different_workspace(store, set_up, monkeypatch, capsys):
    del set_up.accounts[0]
    assert "Multiple" in run(monkeypatch, capsys, "same@example.test", fails=True)
    store.edit("office", "remove")
    assert "isn't on the proxy" in run(monkeypatch, capsys, "same@example.test", fails=True)
    assert not any("select?" in path for path, _ in set_up.requests)


def test_proxy_without_local_logins(store, plugin, monkeypatch, capsys):
    from claude_swap.codex import configured

    plugin.add("id", "one", "personal@example.org")
    typed(monkeypatch, plugin.KEY)
    run(monkeypatch, capsys, "--setup", plugin.address)
    assert configured()
    assert views.snapshot()["proxy"] == {"state": "ok", "selected": None, "selectedOnlyOnProxy": False, **NO_AUTO}
    assert "personal@example.org" in views.text(views.snapshot(internal=True))
    assert "now uses" in run(monkeypatch, capsys, "personal@example.org")
    assert views.snapshot()["proxy"]["selectedOnlyOnProxy"]


def test_echoed_key_is_not_printed_or_saved(store, plugin, monkeypatch, capsys):
    plugin.add("id", "one", plugin.KEY)
    typed(monkeypatch, plugin.KEY)
    assert "can't be read" in run(monkeypatch, capsys, "--setup", plugin.address, fails=True)
    assert not proxy.load(store.root)


def test_prompt_must_be_hidden(store, plugin, monkeypatch, capsys):
    import warnings

    def insecure(prompt):
        warnings.warn("no echo control", getpass.GetPassWarning)
        pytest.fail("would read a visible key")

    typed(monkeypatch, "")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(getpass, "getpass", insecure)
    assert "Cannot hide" in run(monkeypatch, capsys, "--setup", plugin.address, fails=True)
    assert not plugin.requests


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks requires special permissions")
def test_linked_config_is_not_used(store, set_up):
    path = store.root / "proxy.json"
    path.rename(store.root / "target")
    path.symlink_to("target")
    with pytest.raises(CodexError, match="Cannot read"):
        proxy.load(store.root)
    assert not set_up.requests
    assert proxy.forget(store.root) and (store.root / "target").exists()


def test_changed_key_does_not_reuse_the_old_answer(store, set_up):
    assert views.snapshot(reuse_s=60)["proxy"]["state"] == "ok"
    proxy.save(store.root, proxy.Proxy.at(set_up.address, "other-key"))
    assert views.snapshot(reuse_s=60)["proxy"]["state"] == "refused"


def test_combined_list_and_json(store, set_up, monkeypatch, capsys):
    fake = Mock(sequence_file=store.index)
    fake.list_accounts.return_value = {"accounts": [], "schemaVersion": 1}
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock(return_value=fake))
    monkeypatch.setattr(cli, "load_update_settings", lambda _: Mock(check=False))
    invoke(monkeypatch, "list")
    assert "office (same@example.test) [two] (proxy)" in capsys.readouterr().out
    invoke(monkeypatch, "list", "--json")
    result = json.loads(capsys.readouterr().out)["codex"]
    assert result["proxy"]["selected"] == "2"
    assert result["accounts"][1]["proxyActive"] is True
    assert "proxy" not in views.snapshot(status=True)


@pytest.mark.asyncio
async def test_unconfirmed_switch_clears_the_mark_until_checked(set_up, tmp_path, monkeypatch):
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test(size=(100, 40)) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        await highlight(pilot, "codex:")
        set_up.after_switch = "5xx"
        monkeypatch.setattr(app, "request_refresh", lambda: None)
        monkeypatch.setattr(app, "_codex_refreshing", True)
        await pilot.press("p")
        await settle(pilot)
        assert "didn't confirm" in toasts(app)[-1][0]
        assert not any("● proxy" in line for line in shown(app))
        assert set_up.selected == "a"


@pytest.mark.asyncio
async def test_proxy_only_workspaces_are_distinguishable_before_switching(store, set_up, tmp_path, monkeypatch, capsys):
    set_up.add("x", "12345678-blue", "team@example.org")
    set_up.add("y", "12345678-green", "team@example.org")
    labels = ["team@example.org [12345678-b]", "team@example.org [12345678-g]"]
    for text in (views.text(views.snapshot(internal=True)), run(monkeypatch, capsys)):
        assert all(label in text for label in labels)
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test(size=(100, 40)) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        assert all(label in line for label, line in zip(labels, shown(app)[-2:]))
        await highlight(pilot, "proxy:y")
        await pilot.press("p")
        await settle(pilot)
        assert set_up.selected == "y" and labels[1] in toasts(app)[-1][0]


@pytest.mark.asyncio
async def test_indistinguishable_proxy_logins_cannot_be_selected(set_up, tmp_path):
    for key in ("x", "y"):
        set_up.add(key, None, "team@example.org")
    app = make_app(FakeSwitcher([], tmp_path))
    async with app.run_test(size=(100, 40)) as pilot:
        await settle(pilot)
        await pilot.press("s")
        await settle(pilot)
        await highlight(pilot, "proxy:x")
        await pilot.press("p")
        await settle(pilot)
        assert set_up.selected == "b"
        assert not any("select?" in path for path, _ in set_up.requests)


# --- usage from the proxy ----------------------------------------------------


def known(*percents, age=0.0, minutes=(300, 10080), resets=None):
    """The ``usage`` block of an account in the plugin's answer."""
    def stamp(at):
        return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {"readAt": stamp(time.time() - age), "windows": [
        {"usedPercent": percent, "windowMinutes": length, "resetsAt": resets and stamp(time.time() + resets)}
        for percent, length in zip(percents, minutes)]}


def percents(row):
    return [window["usedPercent"] for window in row["usage"]["windows"]]


def test_the_newer_reading_is_shown(store, set_up, monkeypatch):
    views.snapshot()
    set_up.accounts[0]["usage"] = known(50, 60, age=600)
    set_up.accounts[1]["usage"] = known(42.5, 64, age=-5, resets=3600)  # the clocks differ a little
    one, two = views.snapshot(reuse_s=60)["accounts"]
    assert percents(one) == [10, 20]  # cswap's own is newer
    assert percents(two) == [10, 20]  # the dashboard reuses the proxy's last answer for a while
    monkeypatch.setattr(proxy, "_last", None)
    one, two = views.snapshot(reuse_s=60)["accounts"]
    assert percents(one) == [10, 20] and percents(two) == [42.5, 64]
    assert two["usageAgeSeconds"] == 0
    # Nothing of it is stored or used to switch by itself, and no extra request was made.
    assert percents(views.snapshot(reuse_s=60, ask_proxy=False)["accounts"][1]) == [10, 20]
    assert [path.rsplit("/")[-1] for path, _ in set_up.requests] == ["accounts"] * 2


def test_windows_are_told_apart_by_their_length(store, set_up):
    for account in set_up.accounts:
        account["usage"] = known(64, 100, age=-5, minutes=(10080, 300), resets=3600)
    row = views.snapshot(internal=True)["accounts"][0]
    drawn = views.card(row).usage.last_good
    assert drawn["seven_day"]["pct"] == 64 and drawn["five_hour"]["pct"] == 100
    assert views.snapshot(usable_first=True)["accounts"][0]["usableAt"]
    set_up.accounts[0]["usage"] = known(42.5, age=-5, minutes=(10080,))
    assert set(views.card(views.snapshot(internal=True)["accounts"][0]).usage.last_good) == {"seven_day"}


def test_a_passed_reset_is_not_called_a_limit(store, set_up):
    set_up.accounts[0]["usage"] = known(100, 20, age=-5, resets=-60)
    assert "usableAt" not in views.snapshot()["accounts"][0]
    assert views.availability(views.snapshot(internal=True)["accounts"][0]).state == "usable"


@pytest.mark.parametrize("state", ["login expired", "rate limited", "sign in again"])
def test_the_proxy_helps_out_when_cswap_cannot_read(store, set_up, monkeypatch, state):
    reading = {"state": state}
    if state == "rate limited":
        reading |= {"error": "http-429", "retryAfter": None}
    monkeypatch.setattr(views, "_usage", lambda login: dict(reading))
    set_up.accounts[1]["usage"] = known(42, 64)
    lines = views.text(views.snapshot(internal=True)).splitlines()
    lines = "\n".join(lines[lines.index(next(line for line in lines if "office" in line)):])
    if state == "sign in again":  # still the first thing to know
        assert "sign in again: cswap codex login 2" in lines and "last seen 64% used" in lines
    else:
        assert "42%" in lines and "64%" in lines and state not in lines
    row = views.snapshot()["accounts"][1]
    assert row["usage"]["state"] == state and row["lastGoodUsage"]["windows"][0]["usedPercent"] == 42
    set_up.accounts[1]["usage"] = known(42, 64, age=600)
    if state != "sign in again":
        monkeypatch.setattr(proxy, "_last", None)
        assert "last read 10m ago" in views.text(views.snapshot(internal=True))


@pytest.mark.parametrize("change", [
    lambda usage: None,
    lambda usage: [],
    lambda usage: usage | {"windows": []},
    lambda usage: usage | {"windows": None},
    lambda usage: usage | {"readAt": "yesterday"},
    lambda usage: usage | {"readAt": "2027-01-02T10:00:00"},
    lambda usage: known(90, 91, age=-3600),
    lambda usage: known(101, 5),
    lambda usage: known(True, 5),
    lambda usage: known(9, 5, minutes=(300, 0)),
    lambda usage: known(9, 5, minutes=(300, "300")),
    lambda usage: usage | {"windows": [*usage["windows"], {"usedPercent": 1}]},
])
def test_unreadable_figures_are_ignored_on_their_own(store, set_up, change):
    set_up.accounts[0]["usage"] = change(known(90, 91, age=-5))
    set_up.accounts[1]["usage"] = known(42, 64, age=-5)
    view = views.snapshot()
    assert view["proxy"]["state"] == "ok"
    assert [percents(row) for row in view["accounts"]] == [[10, 20], [42, 64]]


def test_named_extra_limits_stay_while_they_are_current(store, set_up, monkeypatch):
    extra = [{"name": "Spark", "usedPercent": 7, "seconds": 18000, "resetAt": None}]
    monkeypatch.setattr(views, "fetch_usage", lambda login: used(10, 20, plan="pro", scoped=extra))
    set_up.accounts[1]["usage"] = known(42, 64, age=-5)
    row = views.snapshot()["accounts"][1]
    assert row["usage"] == {"state": "ok", "windows": row["usage"]["windows"], "scoped": extra}
    assert percents(row) == [42, 64] and row["plan"]["label"] == "Pro"


@pytest.mark.asyncio
async def test_an_account_only_on_the_proxy_gets_bars(store, set_up, tmp_path):
    from claude_swap.tui.widgets import AccountsPanel, ProxyLine

    set_up.add("x", "three", "other@example.test", usage=known(42, 64, resets=3600))
    assert views.text(views.snapshot(internal=True)).split("only on the proxy")[1].count("%") == 2
    app = make_app(FakeSwitcher([make_account(1, active=True)], tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await settle(pilot)
        panel = app.screen.query_one(AccountsPanel).render().plain
        assert "other@example.test   5h 42% · 7d 64% · only on the proxy" in panel
        await pilot.press("s")
        await settle(pilot)
        line = app.screen.query_one(ProxyLine)
        assert line.size.height == 3 and "42%" in line.render().plain
        set_up.accounts[-1]["usage"] = None
        app.request_refresh(full=True)
        await settle(pilot)
        assert line.size.height == 1 and "%" not in line.render().plain
