"""Codex fixtures contain only synthetic credentials, never a real Codex home."""

import base64
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from claude_swap import cli
from claude_swap.codex import CodexError, activity, by_codex, refresh, running, views
from claude_swap.codex.auth import Login
from claude_swap.codex.store import Store
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.fsutil import atomic_write_bytes
from claude_swap.locking import FileLock


REAL_RENEW = by_codex.renew


def jwt(**claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def chat(workspace="work", user="user", refresh="secret-refresh", expires=None):
    return json.dumps({
        "auth_mode": "chatgpt", "OPENAI_API_KEY": None,
        "tokens": {"id_token": jwt(sub=user, email="same@example.test"),
                   "access_token": jwt(exp=expires if expires is not None else int(time.time()) + 900),
                   "account_id": workspace, "refresh_token": refresh},
        "last_refresh": "2026-11-05T00:00:00Z", "future_field": [1, 2],
    }).encode()


def api(key="test-only-key"):
    return json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": key}).encode()


def fake_codex(monkeypatch, popen):
    """Start ``popen`` instead of Codex. The message about an open session still runs ``ps``."""
    monkeypatch.setattr("claude_swap.codex.store.subprocess", types.SimpleNamespace(Popen=popen))


@pytest.fixture
def store(temp_home, monkeypatch):
    monkeypatch.setattr("claude_swap.codex.daemon.running", lambda: False)
    monkeypatch.setattr("claude_swap.codex.store._RENEWAL_WAIT_S", 0.1)
    monkeypatch.setattr(by_codex, "renew", lambda *_: False)  # never ask the real Codex
    home = temp_home / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return Store()


def signin(monkeypatch, store, raw, alias="", target=None):
    def fake_login(cmd, *, env, input, text, cwd):
        assert cmd[:2] == ["codex", "login"]
        assert Path(env["CODEX_HOME"]) == cwd != store.home
        assert "OPENAI_API_KEY" not in env
        (cwd / "auth.json").write_bytes(raw)
        return subprocess.CompletedProcess(cmd, 0)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", fake_login)
        return store.login(target, alias, None, None)


@pytest.fixture
def pair(store, monkeypatch):
    (store.home / "auth.json").write_bytes(chat("one"))
    one = store.add("personal")
    two = signin(monkeypatch, store, chat("two"), "office")
    return one, two


def invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["cswap", *args])
    cli.main()


def test_workspace_identity_rotation_and_latest_credentials(store, pair):
    first, second = pair
    assert first.uid != second.uid
    live = store.home / "auth.json"
    assert Login.read(store.home).uid == first.uid
    with pytest.raises(CodexError, match="Multiple"):
        store.switch("same@example.test")
    refreshed = chat("one", refresh="new-refresh")
    live.write_bytes(refreshed)
    target = store.profile(second.uid) / "auth.json"
    incoming = target.read_bytes()
    store.switch("office")
    assert live.read_bytes() == incoming and not target.exists()
    store.switch()
    assert live.read_bytes() == refreshed
    assert not (store.profile(first.uid) / "auth.json").exists()
    assert "refresh" not in store.index.read_text()
    if os.name != "nt":
        for path in [live, target, store.index]:
            assert path.stat().st_mode & 0o077 == 0


def test_first_switch_from_empty_store_and_disabled_rotation(store, monkeypatch):
    signin(monkeypatch, store, api(), "first")
    signin(monkeypatch, store, api("two"), "second")
    store.switch("1")
    store.edit("second", "disable")
    with pytest.raises(CodexError, match="enabled"):
        store.switch()
    store.switch("second")
    store.edit("first", "alias", "home")
    store.switch("home")
    assert (store.home / "auth.json").read_bytes() == api()
    with pytest.raises(CodexError, match="already taken"):
        store.edit("home", "alias", "SECOND")
    with pytest.raises(CodexError, match="live"):
        store.edit("home", "remove")
    store.edit("second", "remove")
    assert len(store.accounts) == 1


@pytest.mark.parametrize("bad", [b"{", b"{}", b'{"other_sessions":[{}]}', b'{"tokens":null}', b'{"tokens":{"access_token":"x","id_token":"x"}}'])
def test_malformed_login_never_overwrites_a_slot(store, pair, bad):
    live = store.home / "auth.json"
    live.write_bytes(bad)
    with pytest.raises(CodexError):
        store.switch("2")
    assert live.read_bytes() == bad
    assert Login.read(store.profile(pair[1].uid)).uid == pair[1].uid


def test_changed_login_never_overwrites_a_slot(store, pair):
    live = store.home / "auth.json"
    live.write_bytes(chat("one", user="another-user"))
    with pytest.raises(CodexError, match="Unmanaged"):
        store.switch("2")
    assert not (store.profile(pair[0].uid) / "auth.json").exists()


@pytest.mark.parametrize("setting", ["auto", "keyring", "ephemeral"])
def test_non_file_store_is_not_changed(store, pair, setting):
    config = store.home / "config.toml"
    config.write_text(f'cli_auth_credentials_store = "{setting}"')
    with pytest.raises(CodexError, match="file-backed"):
        store.switch("2")
    assert Login.read(store.home).uid == pair[0].uid
    assert setting in config.read_text()


def test_failed_switch_rolls_back_and_recovers_crash(store, pair, monkeypatch):
    first, second = pair
    replace = os.replace
    live = store.home / "auth.json"
    before = live.read_bytes()

    def fail_publish(source, dest):
        if dest == live:
            raise PermissionError
        return replace(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_publish)
        with pytest.raises(PermissionError):
            store.switch("2")
    assert not store.journal.exists()
    assert live.read_bytes() == before
    staged = store.profile(first.uid) / "auth.json"
    assert not staged.exists()
    # Crash just before the commit rename, then just after it.
    txn = json.dumps({"from": first.uid, "to": second.uid})
    store.journal.write_text(txn)
    staged.write_bytes(before)
    with store.locked():
        assert not staged.exists()
    store.switch("2")
    store.journal.write_text(txn)
    with store.locked():
        assert not store.journal.exists()
        assert staged.read_bytes() == before


def codex_renewal(store, change):
    """Save a renewal as Codex 0.179.0 does (login/src/auth/storage_commit.rs,
    ``rotate_grant``): in the live login or else in ``other_sessions``, wherever the
    login it renewed still is. Otherwise the new tokens are gone. Returns the thread."""
    path = store.home / "auth.json"
    sent = json.loads(path.read_bytes())["tokens"]

    def switched():
        try:
            doc = json.loads(path.read_bytes())
        except PermissionError:  # Windows: the file is being replaced
            return False
        return Login.parse(json.dumps(doc | {"other_sessions": []}).encode()).workspace != sent["account_id"]

    def save():
        deadline = time.time() + 5
        while not switched() and time.time() < deadline:
            time.sleep(0.01)
        with FileLock(store.home / "auth.lock"), FileLock(store.home / "auth.json.lock"):
            doc = json.loads(path.read_bytes())
            for login in [doc, *doc.get("other_sessions", [])]:
                if login["tokens"] == sent:
                    login["tokens"] = sent | change
                    atomic_write_bytes(path, json.dumps(doc).encode())
                    return

    thread = threading.Thread(target=save)
    thread.start()
    return thread


@pytest.fixture
def due(store, pair):
    """The pair, with a live login that Codex is about to renew."""
    (store.home / "auth.json").write_bytes(chat("one", expires=int(time.time()) + 60))
    return pair


def test_switch_during_a_renewal_keeps_the_new_login(store, due, monkeypatch):
    monkeypatch.setattr("claude_swap.codex.store._RENEWAL_WAIT_S", 10, raising=False)
    first, second = due
    incoming = json.loads(Login.read(store.profile(second.uid)).raw)
    new = json.loads(chat("one", refresh="renewed"))["tokens"]
    codex = codex_renewal(store, new)
    store.switch("2")
    codex.join()
    saved = json.loads(Login.read(store.profile(first.uid)).raw)
    assert saved["tokens"] == new
    assert "cswap" not in saved and saved["future_field"] == [1, 2]
    assert json.loads((store.home / "auth.json").read_bytes()) == incoming
    assert not store.journal.exists()
    store.switch("1")
    assert b"renewed" in Login.read(store.home).raw


def test_a_refused_read_right_after_the_switch_loses_nothing(store, due, monkeypatch):
    """Windows can refuse it for a moment, for example while a virus scanner has the file."""
    # The fixture's 0.1 s can expire in a single lock retry by the renewal thread.
    monkeypatch.setattr("claude_swap.codex.store._RENEWAL_WAIT_S", 10)
    first, second = due
    live, read, refused = store.home / "auth.json", Path.read_bytes, []
    incoming = read(store.profile(second.uid) / "auth.json")
    catch = store._catch_renewal

    def switched(outgoing, *more):
        # It builds on the login it is given, so that must be what the live file holds.
        assert read(live) == incoming
        assert all(login.raw == incoming for login in more if isinstance(login, Login))
        catch(outgoing, *more)

    def refuse_once(path):
        if path == live and store.switched and not refused and threading.current_thread() is threading.main_thread():
            refused.append(path)
            raise PermissionError
        return read(path)

    monkeypatch.setattr(store, "_catch_renewal", switched)
    monkeypatch.setattr(Path, "read_bytes", refuse_once)
    new = json.loads(chat("one", refresh="renewed"))["tokens"]
    codex = codex_renewal(store, new)
    store.switch("2")
    codex.join()
    assert refused and json.loads(Login.read(store.profile(first.uid)).raw)["tokens"] == new
    assert json.loads(read(live)) == json.loads(incoming)


@pytest.mark.parametrize("times, works", [(1, True), (99, False)])
def test_a_busy_live_login_is_replaced_on_a_retry_or_kept(store, pair, monkeypatch, times, works):
    live, replace, refused = store.home / "auth.json", os.replace, []
    before = live.read_bytes()

    def busy(source, dest):
        if dest == live and len(refused) < times:
            refused.append(dest)
            error = PermissionError(13, "Access is denied")
            error.winerror = 5
            raise error
        replace(source, dest)

    monkeypatch.setattr("claude_swap.fsutil.sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "replace", busy)
    began = time.monotonic()
    if works:
        store.switch("2")
        assert Login.read(store.home).uid == pair[1].uid
    else:
        with pytest.raises(PermissionError):
            store.switch("2")
        assert live.read_bytes() == before and not store.switched
        assert not (store.profile(pair[0].uid) / "auth.json").exists()
        assert Login.read(store.profile(pair[1].uid)).uid == pair[1].uid
    assert not store.journal.exists()
    assert time.monotonic() - began < 4  # Codex 0.179.0 waits 5 seconds for the locks


def test_switch_waits_only_if_codex_may_be_renewing(store, pair, monkeypatch):
    waits = Mock(side_effect=store._catch_renewal)
    monkeypatch.setattr(store, "_catch_renewal", waits)
    before = Login.read(store.profile(pair[1].uid)).raw
    store.switch("2")
    assert not waits.called and Login.read(store.home).raw == before
    store.switch("1")
    # No renewal arrives: both logins are as they were.
    old = chat("one", expires=1)
    (store.home / "auth.json").write_bytes(old)
    store.switch("2")
    assert waits.called and not store.journal.exists()
    assert Login.read(store.profile(pair[0].uid)).raw == old
    assert json.loads(Login.read(store.home).raw) == json.loads(before)
    # Codex doesn't look beside an API key.
    signin(monkeypatch, store, api(), "key")
    (store.home / "auth.json").write_bytes(chat("two", expires=1))
    waits.reset_mock()
    store.switch("key")
    assert not waits.called and Login.read(store.home).raw == api()


@pytest.mark.parametrize("raw, due", [
    (chat(expires=1), True), (chat(expires=int(time.time()) + 3600), False),
    (chat(expires=1, refresh=""), False), (api(), False),
    (chat(expires="none"), True),  # last renewed in November
    (chat(expires="none").replace(b"2026-11-05", b"2999-01-01"), False),
    (chat(expires="none").replace(b"2026-11-05T00:00:00Z", b"?"), False),
], ids=["expired", "fresh", "no refresh token", "API key", "old", "recent", "unknown"])
def test_when_codex_renews_a_login(raw, due):
    assert Login.parse(raw).renewal_due is due


def stop_while_waiting(store, monkeypatch, change):
    """Switch, but stop before the cleanup. ``change`` edits the copy left behind."""
    with monkeypatch.context() as patch:
        patch.setattr(store, "_collect", Mock(side_effect=LockError))
        store.switch("2")
    live = store.home / "auth.json"
    doc = json.loads(live.read_bytes())
    change(doc["other_sessions"][0])
    live.write_text(json.dumps(doc))


@pytest.mark.parametrize("change", [
    lambda copy: copy.update(tokens=None), lambda copy: copy.pop("tokens"),
    lambda copy: copy.update(tokens={}), lambda copy: copy.update(json.loads(chat("three"))),
], ids=["null", "missing", "empty", "another account"])
def test_unusable_copy_is_dropped(store, due, monkeypatch, change):
    before = Login.read(store.home)
    stop_while_waiting(store, monkeypatch, change)
    with store.locked():
        assert not store.journal.exists()
    assert "other_sessions" not in json.loads((store.home / "auth.json").read_bytes())
    assert Login.read(store.profile(due[0].uid)) == before
    store.switch("1")
    assert Login.read(store.home) == before


def test_next_command_finishes_an_interrupted_wait(store, due, monkeypatch):
    first, _ = due
    stop_while_waiting(store, monkeypatch, lambda copy: copy["tokens"].update(refresh_token="renewed"))
    with store.locked():
        assert not store.journal.exists()
    assert b"renewed" in Login.read(store.profile(first.uid)).raw
    assert Login.read(store.home).workspace == "two"


def test_signing_out_while_a_switch_waits_leaves_nothing_stuck(store, due, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _s: (store.home / "auth.json").unlink(missing_ok=True))
    store.switch("2")
    assert not store.journal.exists()
    with store.locked():
        assert Login.read(store.profile(due[0].uid))


def test_second_login_added_in_codex_is_left_alone(store, pair):
    live = store.home / "auth.json"
    doc = json.loads(live.read_bytes()) | {"other_sessions": [json.loads(chat("three"))]}
    live.write_text(json.dumps(doc))
    store.journal.write_text(json.dumps({"action": "collect", "uid": pair[1].uid}))
    with store.locked():
        assert json.loads(live.read_bytes()) == doc


def test_codex_writer_lock_blocks_switch(store, pair):
    with FileLock(store.home / "auth.lock"):
        with pytest.raises(LockError):
            store.switch("2")
    assert Login.read(store.home).uid == pair[0].uid


def test_login_in_wrong_workspace_leaves_original_intact(store, pair, monkeypatch):
    profile = store.profile(pair[1].uid)
    original = Login.read(profile)
    with pytest.raises(CodexError, match="matching"):
        signin(monkeypatch, store, chat("other"), target="office")
    assert Login.read(profile) == original
    assert not list(store.root.glob("signin-*"))
    signin(monkeypatch, store, chat("two", refresh="replaced"), target="office")
    assert b"replaced" in Login.read(profile).raw


def test_isolated_run_cannot_be_switched_or_removed(store, pair, monkeypatch):
    profile = store.profile(pair[1].uid)
    monkeypatch.setenv("OPENAI_API_KEY", "override")
    before = Login.read(store.home)
    refreshed = chat("two", refresh="new")

    class Child:
        pid = os.getpid()

        def __init__(self, args, env):
            assert args == ["codex", "--no-daemon", "exec", "--json"]
            assert env["CODEX_HOME"] == str(profile)
            assert "OPENAI_API_KEY" not in env

        def wait(self):
            for operation in [lambda: Store().switch("2"), lambda: Store().edit("2", "remove"),
                              lambda: Store().run("2", [])]:
                with pytest.raises(CodexError, match="is open in `cswap codex run`"):
                    operation()
            (profile / "auth.json").write_bytes(refreshed)
            return 42

        def poll(self):
            return 42

    fake_codex(monkeypatch, Child)
    assert store.run("2", ["exec", "--json"]) == 42
    assert Login.read(store.home) == before
    assert not (profile / "run.pid").exists()
    store.switch("2")
    assert Login.read(store.home).raw == refreshed


def test_usage_windows_cache_and_secret_redaction(store, pair, monkeypatch):
    calls = []

    def open_request(request, timeout):
        calls.append(request)
        assert not store.journal.exists()
        with Store().locked():  # network never holds a storage lock
            pass
        assert request.full_url == "https://chatgpt.com/backend-api/wham/usage"
        assert "secret-refresh" not in str(request.headers)
        return io.BytesIO(json.dumps({"rate_limit": {
            "primary_window": {"used_percent": 17, "limit_window_seconds": 18000, "reset_at": int(time.time()) + 3600},
            "secondary_window": {"used_percent": 31, "limit_window_seconds": 604800},
        }}).encode())

    monkeypatch.setattr(views.urllib.request, "build_opener", lambda *_: Mock(open=open_request))
    first = views.snapshot()
    assert views.snapshot(reuse_s=60) == first
    assert len(calls) == 2
    assert {req.get_header("Chatgpt-account-id") for req in calls} == {"one", "two"}
    rendered = views.text(views.snapshot(reuse_s=60, internal=True))
    assert "├ 5h:" in rendered and "17%" in rendered
    assert "└ 7d:" in rendered and "31%" in rendered
    assert all(s not in json.dumps(first) + rendered for s in ("secret-refresh", "header.", pair[0].uid))
    assert len(views.snapshot(status=True, reuse_s=60)["accounts"]) == 1


@pytest.mark.parametrize("error", [OSError(), urllib.error.HTTPError("", 401, "", {}, None), ValueError()])
def test_usage_error_retains_accounts(store, pair, monkeypatch, error):
    monkeypatch.setattr(views.urllib.request, "build_opener", Mock(side_effect=error))
    result = views.snapshot(internal=True)
    assert len(result["accounts"]) == 2
    assert "usage unavailable" in views.text(result)


def test_expired_and_api_credentials_are_not_sent(store, monkeypatch):
    signin(monkeypatch, store, api(), "api")
    signin(monkeypatch, store, chat(expires=0), "old")
    monkeypatch.setattr(views.urllib.request, "build_opener", Mock(side_effect=AssertionError))
    monkeypatch.setattr(refresh, "open_no_redirect", Mock(side_effect=OSError))
    result = views.snapshot()
    assert [r["usage"]["state"] for r in result["accounts"]] == ["API key", "login expired"]


@pytest.fixture
def server(monkeypatch):
    """Grants each refresh token once and answers usage for any login it issued."""
    seen = types.SimpleNamespace(grants=[], error=None, during=lambda: None,
                                 checks=[], usage_error=None, usage_during=lambda: None, usage_extra={}, reply={})

    def grant(request, timeout):
        assert request.full_url == "https://auth.openai.com/oauth/token"
        body = json.loads(request.data)
        assert body["grant_type"] == "refresh_token" and body["client_id"]
        seen.grants.append(body["refresh_token"])
        seen.during()
        if seen.error:
            status, reply = seen.error
            raise urllib.error.HTTPError("", status, "", {}, io.BytesIO(json.dumps(reply).encode()))
        return io.BytesIO(json.dumps({
            "access_token": jwt(exp=int(time.time()) + 900),
            "refresh_token": body["refresh_token"] + "-next",
        } | seen.reply).encode())

    def usage(request, timeout):
        seen.checks.append(request.get_header("Chatgpt-account-id"))
        seen.usage_during()
        if seen.usage_error:
            raise seen.usage_error
        return io.BytesIO(json.dumps({"plan_type": "plus", "rate_limit": {
            "primary_window": {"used_percent": 5, "limit_window_seconds": 18000}},
            **seen.usage_extra}).encode())

    monkeypatch.setattr(refresh, "open_no_redirect", grant)
    monkeypatch.setattr(views.urllib.request, "build_opener", lambda *_: Mock(open=usage))
    return seen


def states():
    return [row["usage"]["state"] for row in views.snapshot()["accounts"]]


def test_expired_saved_login_is_renewed_once_and_saved(store, pair, server):
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", refresh="idle", expires=0))
    assert states() == ["ok", "ok"]
    assert states() == ["ok", "ok"]
    assert server.grants == ["idle"]
    doc = json.loads(idle.read_bytes())
    assert doc["tokens"]["refresh_token"] == "idle-next"
    assert doc["future_field"] == [1, 2] and doc["last_refresh"] > "2026-11-05T00:00:00Z"
    if os.name != "nt":
        assert idle.stat().st_mode & 0o777 == 0o600
    assert store.switch("office").uid == pair[1].uid


def test_login_in_use_is_never_renewed_by_cswap(store, pair, server, monkeypatch):
    live = store.home / "auth.json"
    assert states() == ["ok", "ok"]
    live.write_bytes(expired := chat("one", expires=0))
    later = time.time() + 240
    monkeypatch.setattr("claude_swap.codex.store.time.time", lambda: later)
    assert states() == ["login expired", "ok"]
    for status in (False, True):
        row = views.snapshot(status=status)["accounts"][0]
        assert row["usage"] == {"state": "login expired", "note": "run codex to renew it"}
        shown = views.text(views.snapshot(status=status, internal=True), status=status)
        assert "last read 4m ago (login expired, run codex to renew it)" in shown and "5%" in shown
        assert row["lastGoodUsage"]["windows"][0]["usedPercent"] == 5
    assert live.read_bytes() == expired

    # A switch between the check and the renewal puts a saved login in use.
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", expires=0))
    seen = Login.read(idle.parent)
    store.switch("office")
    assert Store().renew(seen) is None
    assert not server.grants


FAKE_CODEX = """
import json, os, sys, time
mode, log, *args = sys.argv[1:]
home = os.environ["CODEX_HOME"]
def say(**message):
    print(json.dumps(message), flush=True)
def save():
    os.replace(os.path.join(home, "renewed.json"), os.path.join(home, "auth.json"))
asked = []
for line in sys.stdin:
    message = json.loads(line)
    asked.append(message["method"])
    if message["method"] == "initialize":
        say(method="some/notification", params={})
        say(id=message["id"], result={})
    if message["method"] == "getAuthStatus":
        assert message["params"] == {"includeToken": True, "refreshToken": False}
        if mode == "renews":
            save()
        if mode == "too old":
            say(id=message["id"], error={"code": -32600, "message": "unknown variant"})
        elif mode != "late":
            say(id=message["id"], result={"authMethod": "chatgpt", "authToken": None if mode == "refused" else "old"})
if mode == "late":
    time.sleep(1)
    save()
with open(log, "a") as file:
    print(json.dumps([asked, args, "OPENAI_API_KEY" in os.environ]), file=file)
"""


@pytest.fixture
def codex(store, pair, server, monkeypatch, tmp_path):
    """The login in use has expired, and a stand-in runs instead of Codex's own server."""
    fake = types.SimpleNamespace(mode="renews", starts=0, others={}, log=tmp_path / "log", ended=None)
    (tmp_path / "codex.py").write_text(FAKE_CODEX)
    (store.home / "auth.json").write_bytes(chat("one", expires=0))
    (store.home / "renewed.json").write_bytes(chat("one", refresh="from-codex"))
    start = subprocess.Popen

    def popen(command, **kwargs):
        assert command[:2] == ["codex", "app-server"]
        if fake.mode == "missing":
            raise FileNotFoundError
        fake.starts += 1
        fake.ended = start([sys.executable, str(tmp_path / "codex.py"), fake.mode, str(fake.log), *command[2:]], **kwargs)
        return fake.ended

    monkeypatch.setenv("OPENAI_API_KEY", "not-for-codex")
    monkeypatch.setattr(by_codex.subprocess, "Popen", popen)
    monkeypatch.setattr(by_codex, "_processes", lambda: {os.getpid(): (1, "python"), **fake.others})
    monkeypatch.setattr(by_codex, "renew", REAL_RENEW)
    return fake


def test_codex_renews_the_expired_login_in_use(store, server, codex):
    assert states() == states() == ["ok", "ok"]
    assert codex.starts == 1 and not server.grants
    assert json.loads((store.home / "auth.json").read_bytes())["tokens"]["refresh_token"] == "from-codex"
    assert codex.ended.wait(10) == 0  # it was not killed, and ends when cswap is done
    asked, args, has_key = json.loads(codex.log.read_text())
    assert asked == ["initialize", "initialized", "getAuthStatus"] and not has_key
    assert args == ["-c", 'cli_auth_credentials_store="file"']


@pytest.mark.parametrize("mode", ["old", "too old", "missing"])
def test_login_in_use_waits_when_codex_cannot_renew_it(store, codex, monkeypatch, mode):
    codex.mode = mode
    assert states() == states() == ["login expired", "ok"]
    assert views.snapshot()["accounts"][0]["usage"]["note"] == "run codex to renew it"
    assert codex.starts == (mode != "missing")  # not started again at every check
    later = time.time() + 301
    monkeypatch.setattr("claude_swap.codex.store.time.time", lambda: later)
    codex.mode = "renews"
    assert states() == ["ok", "ok"]


def test_login_in_use_that_is_refused_needs_a_sign_in(store, codex):
    codex.mode = "refused"
    assert states() == states() == ["sign in again", "ok"]
    assert codex.starts == 1
    assert "sign in again: codex login" in views.text(views.snapshot(internal=True))
    (store.home / "auth.json").write_bytes(chat("one", refresh="signed-in-again"))
    assert states() == ["ok", "ok"]


def test_late_renewal_is_picked_up_by_the_next_check(store, codex, monkeypatch):
    codex.mode = "late"
    monkeypatch.setattr(by_codex, "WAIT_S", 1)
    assert states() == ["login expired", "ok"]
    assert codex.ended.wait(10) == 0
    assert states() == ["ok", "ok"] and codex.starts == 1


def test_login_in_use_is_left_to_a_codex_that_is_open(store, codex):
    codex.others = {50: (1, "codex")}
    note = "your open Codex renews it with the next message"
    assert views.snapshot()["accounts"][0]["usage"] == {"state": "login expired", "note": note}
    assert views.snapshot(reuse_s=60)["accounts"][0]["usage"]["note"] == note
    assert not codex.starts
    codex.others = {}
    assert states() == ["ok", "ok"]


def test_codex_is_not_started_for_a_login_it_does_not_keep_in_the_file(store, codex):
    (store.home / "config.toml").write_text('cli_auth_credentials_store = "keyring"')
    by_codex_login = Login.read(store.home)
    with pytest.raises(CodexError, match="file-backed"):
        Store().renew(by_codex_login)
    doc = json.loads(chat("one", expires=0))
    del doc["tokens"]["refresh_token"]
    (store.home / "config.toml").unlink()
    (store.home / "auth.json").write_text(json.dumps(doc))
    assert states() == ["login expired", "ok"] and not codex.starts


@pytest.mark.parametrize("held, state, starts", [
    ("same", "login expired", 0),     # it couldn't renew it now
    ("renewed", "ok", 0),
    ("refused", "sign in again", 1),  # asked once more, by a Codex that has just read the file
    ("other", "ok", 1),               # a switch without a restart: it has the previous login
])
def test_shared_server_is_asked_first(store, codex, monkeypatch, held, state, starts):
    login = Login.read(store.home)
    codex.mode = "refused" if held == "refused" else "renews"

    class Shared:
        def __init__(self, until):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

        def open(self):
            pass

        def call(self, method, **_params):
            if held == "renewed":
                os.replace(store.home / "renewed.json", store.home / "auth.json")
            return {"authMethod": "chatgpt", "authToken": {"same": login.access, "refused": None}.get(held, "another")}

    monkeypatch.setattr(activity, "_no_listener", lambda path: False)
    monkeypatch.setattr(activity, "_Server", Shared)
    assert states() == [state, "ok"] and codex.starts == starts


@pytest.mark.parametrize("processes, shared, other", [
    ({}, False, False),
    ({50: (1, "codex")}, False, True),
    ({50: (1, "Codex.exe")}, False, True),
    ({70: (1, "codex"), 71: (1, "codex")}, True, False),               # the server and its updater
    ({70: (1, "codex")}, False, True),                                 # a server that is starting
    ({70: (1, "codex"), 50: (1, "codex")}, True, True),
    ({60: (1, "node"), 61: (60, "codex"), 62: (61, "codex-helper")}, False, False),  # cswap codex run
    ({60: (1, "node"), 61: (2, "codex"), 2: (61, "sh")}, False, True),
])
def test_which_codex_may_use_the_login(store, monkeypatch, processes, shared, other):
    folder = store.home / "app-server-daemon"
    folder.mkdir()
    (folder / "daemon.pid").write_text('{"pid": 70}')
    (folder / "daemon-updater.pid").write_text('{"pid": 71}')
    (folder / "app-server.pid").write_text("damaged")
    monkeypatch.setattr(by_codex, "_processes", lambda: {os.getpid(): (1, "python"), **processes})
    assert by_codex._other_codex(store.home, shared, {60}) is other


@pytest.mark.parametrize("answer", [OSError, subprocess.TimeoutExpired("ps", 5), dict])
def test_unknown_processes_count_as_an_open_codex(store, monkeypatch, answer):
    monkeypatch.setattr(by_codex, "_processes", Mock(side_effect=answer))
    assert by_codex._other_codex(store.home, False, set())


def test_processes_are_listed_with_their_names():
    processes = by_codex._processes()
    assert "python" in processes[os.getpid()][1].lower()
    if os.name != "nt":
        assert processes[os.getpid()][0] == os.getppid()


def test_renewal_blocks_a_switch_but_not_other_accounts(store, pair, server):
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", expires=0))

    def during():
        with Store().locked():
            pass
        for action in (lambda: Store().switch("office"), lambda: Store().run("office", [])):
            with pytest.raises(LockError):
                action()

    server.during = during
    assert states() == ["ok", "ok"]


@pytest.mark.parametrize("error, state, tries", [
    ((400, {"error": "invalid_grant"}), "sign in again", 1),
    ((401, {"error": {"code": "refresh_token_reused"}}), "sign in again", 1),
    ((403, {"error": "invalid_grant"}), "sign in again", 1),
    ((503, {}), "login expired", 2),
    ((302, {"error": "invalid_grant"}), "login expired", 2),
    ((429, {"error": "invalid_grant"}), "login expired", 2),
    ((500, {"error": {"code": "refresh_token_reused"}}), "login expired", 2),
])
def test_failed_renewal_keeps_the_login(store, pair, server, monkeypatch, error, state, tries):
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", expires=0))
    before = idle.read_bytes()
    server.error = error
    assert states() == states() == ["ok", state]
    assert len(server.grants) == 1  # no immediate retry
    later = time.time() + 120
    monkeypatch.setattr("claude_swap.codex.store.time.time", lambda: later)
    assert states()[1] == state
    assert len(server.grants) == tries and idle.read_bytes() == before
    idle.write_bytes(chat("two", refresh="signed-in-again", expires=0))
    server.error = None
    assert states() == ["ok", "ok"]


@pytest.fixture
def unsaved(store, pair, server, monkeypatch):
    """The second account's login was renewed, but its auth.json can't be replaced."""
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", refresh="idle", expires=0))
    write = atomic_write_bytes

    def refuse(path, *args, **kwargs):
        if Path(path) == profile / "auth.json":
            raise PermissionError
        write(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("claude_swap.codex.store.atomic_write_bytes", refuse)
        before = (profile / "auth.json").read_bytes()
        for _ in range(2):
            view = views.snapshot(internal=True)
            assert view["accounts"][1]["usage"] == {
                "state": "renewed login not saved", "note": "cswap will try again"}
            assert "renewed login not saved, cswap will try again" in views.text(view)
        assert (profile / "auth.json").read_bytes() == before
        with pytest.raises(CodexError, match="not saved"):
            store.switch("office")
    kept = profile / "renewal.json"
    assert "idle-next" in kept.read_text() and server.grants == ["idle"]
    if os.name != "nt":
        assert kept.stat().st_mode & 0o777 == 0o600
    return profile


def refresh_token(home):
    return json.loads((home / "auth.json").read_bytes())["tokens"]["refresh_token"]


@pytest.mark.parametrize("by", ["check", "switch", "run"])
def test_unsaved_renewal_is_finished_by_the_next_use(store, unsaved, server, monkeypatch, by):
    home = unsaved
    if by == "check":
        assert states() == ["ok", "ok"]
    elif by == "switch":
        store.switch("office")
        home = store.home
    else:
        fake_codex(monkeypatch, Mock(side_effect=OSError))
        with pytest.raises(OSError):
            store.run("office", [])
    assert refresh_token(home) == "idle-next" and server.grants == ["idle"]
    assert "idle-next" not in (unsaved / "renewal.json").read_text()


@pytest.mark.parametrize("expires", [0, 60])
def test_run_stops_when_the_saved_login_is_refused(store, pair, server, monkeypatch, expires):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", expires=expires and int(time.time()) + expires))
    before = (profile / "auth.json").read_bytes()
    fake_codex(monkeypatch, start := Mock(side_effect=AssertionError))
    server.error = (400, {"error": "invalid_grant"})
    for _ in range(2):  # the second time without asking again
        with pytest.raises(CodexError, match=r"Account-2 \(office\).* refused .*: cswap codex login 2$"):
            store.run("2", [])
    assert len(server.grants) == 1 and not start.called
    assert (profile / "auth.json").read_bytes() == before
    assert not (profile / "config.toml").exists() and not (profile / "run.pid").exists()
    # A login saved since then is not the refused one.
    (profile / "auth.json").write_bytes(chat("two", refresh="signed-in-again"))
    child = Mock(pid=12346)
    child.wait.return_value = child.poll.return_value = 0
    fake_codex(monkeypatch, Mock(return_value=child))
    assert store.run("2", []) == 0 and len(server.grants) == 1


@pytest.mark.parametrize("error, saved", [
    (None, "idle-next"), ((503, {}), "idle"), ((429, {"error": "invalid_grant"}), "idle"), ("offline", "idle"),
])
def test_run_starts_with_a_renewed_login_or_lets_codex_try(store, pair, server, monkeypatch, error, saved):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", refresh="idle", expires=0))
    if error == "offline":
        server.during = Mock(side_effect=urllib.error.URLError("no network"))
    else:
        server.error = error
    seen = []
    child = Mock(pid=12346)
    child.wait.side_effect = lambda: seen.append(refresh_token(profile)) or 0
    child.poll.return_value = 0
    fake_codex(monkeypatch, Mock(return_value=child))
    assert store.run("2", []) == 0
    assert seen == [saved] and server.grants == ["idle"]


def test_run_leaves_a_login_that_is_not_due_alone(store, pair, server, monkeypatch):
    fake_codex(monkeypatch, Mock(side_effect=OSError))
    with pytest.raises(OSError):
        store.run("2", [])
    assert not server.grants


@pytest.mark.parametrize("kept", [True, False])
def test_run_stops_when_the_renewed_login_cannot_be_saved(store, pair, server, monkeypatch, kept):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", refresh="idle", expires=0))
    real = Store._note_renewal

    def note(self, login, **outcome):
        if "renewed" in outcome and not kept:
            raise OSError(28, "No space left on device")
        real(self, login, **outcome)

    fake_codex(monkeypatch, start := Mock(side_effect=OSError))
    with monkeypatch.context() as patch:
        patch.setattr("claude_swap.codex.store.atomic_write_bytes", Mock(side_effect=PermissionError))
        patch.setattr(Store, "_note_renewal", note)
        with pytest.raises(CodexError, match="not saved.*disk space and file permissions") as stopped:
            store.run("2", [])
    assert ("cswap codex login 2" in str(stopped.value)) is not kept  # only when nothing else helps
    assert refresh_token(profile) == "idle" and not start.called
    if kept:
        with pytest.raises(OSError):
            store.run("2", [])
        assert refresh_token(profile) == "idle-next" and start.called
    assert server.grants == ["idle"]


def test_unsaved_renewal_is_not_put_off_by_a_recent_check(store, unsaved, server):
    assert views.snapshot(reuse_s=60)["accounts"][1]["usage"]["state"] == "ok"
    assert refresh_token(unsaved) == "idle-next"


def test_unsaved_renewal_is_shown_over_old_numbers_without_asking(store, pair, server, monkeypatch):
    assert states() == ["ok", "ok"]
    seen = Login.read(store.profile(pair[1].uid))  # not expired: the server refused it
    renewed = chat("two", refresh="renewed")
    store._note_renewal(seen, renewed=renewed.decode())
    asked = server.checks.count("two")
    with monkeypatch.context() as patch:
        patch.setattr("claude_swap.codex.store.atomic_write_bytes", Mock(side_effect=PermissionError))
        rendered = views.text(views.snapshot(internal=True)).split("office")[1]
        assert "renewed login not saved, cswap will try again" in rendered and "last seen 5% used" in rendered
        assert views.snapshot()["accounts"][1]["lastGoodUsage"]
    assert server.checks.count("two") == asked
    assert states() == ["ok", "ok"] and refresh_token(store.profile(pair[1].uid)) == "renewed"


def test_unsaved_renewal_never_replaces_a_newer_login(store, unsaved, server, monkeypatch):
    (unsaved / "auth.json").write_bytes(chat("two", refresh="newer"))
    assert states() == ["ok", "ok"]
    assert refresh_token(unsaved) == "newer"
    signin(monkeypatch, store, chat("two", refresh="signed-in-again"), target="office")
    assert refresh_token(unsaved) == "signed-in-again"
    assert not (unsaved / "renewal.json").exists()


@pytest.mark.parametrize("interrupted", [False, True])
def test_remove_deletes_an_unsaved_renewal(store, unsaved, monkeypatch, interrupted):
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(Store, "_save", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                store.edit("office", "remove")
        (unsaved / "renewal.json").write_text("{}")  # as if stopped a step earlier
        with Store().locked():
            pass
    else:
        store.edit("office", "remove")
    assert not (unsaved / "auth.json").exists() and not (unsaved / "renewal.json").exists()


@pytest.mark.parametrize("reply", [
    {"id_token": jwt(sub="someone-else", email="other@example.test")},
    {"access_token": "not\na token"},
])
def test_renewed_login_that_does_not_match_is_kept_aside(store, pair, server, monkeypatch, reply):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(expired := chat("two", refresh="idle", expires=0))
    server.reply = reply
    for _ in range(2):
        assert views.snapshot()["accounts"][1]["usage"] == {
            "state": "renewed login not saved",
            "note": "it doesn't match this account, sign in again"}
    shown = views.card(views.snapshot(internal=True)["accounts"][1]).usage.sentinel
    assert shown == "renewed login doesn't match, sign in again: cswap codex login 2"
    with pytest.raises(CodexError, match="doesn't match this account"):
        store.switch("office")
    assert server.grants == ["idle"] and (profile / "auth.json").read_bytes() == expired
    assert "idle-next" in (profile / "renewal.json").read_text()
    signin(monkeypatch, store, chat("two"), target="office")
    assert states() == ["ok", "ok"]


def test_renewal_survives_when_only_the_copy_fails(store, pair, server, monkeypatch):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", refresh="idle", expires=0))
    note = Store._note_renewal

    def fail_to_keep(self, login, **outcome):
        if "renewed" in outcome:
            raise OSError
        note(self, login, **outcome)

    monkeypatch.setattr(Store, "_note_renewal", fail_to_keep)
    assert states() == ["ok", "ok"]
    assert refresh_token(profile) == "idle-next"


def test_renewal_reply_without_an_access_token_still_saves_the_rest(store, pair, server):
    profile = store.profile(pair[1].uid)
    (profile / "auth.json").write_bytes(chat("two", refresh="idle", expires=0))
    server.reply = {"access_token": None}
    assert states() == ["ok", "login expired"]
    assert refresh_token(profile) == "idle-next"


@pytest.mark.parametrize("case", ["running", "other issuer", "override"])
def test_logins_left_to_codex(store, pair, server, monkeypatch, case):
    profile = store.profile(pair[1].uid)
    doc = json.loads(chat("two", expires=0))
    if case == "running":
        (profile / "run.pid").write_text(str(os.getpid()))
    elif case == "other issuer":
        doc["tokens"]["oauth_provenance"] = {"issuer": "https://login.example.test", "client_id": "x"}
    else:
        monkeypatch.setenv("CODEX_REFRESH_TOKEN_URL_OVERRIDE", "https://login.example.test")
    (profile / "auth.json").write_text(json.dumps(doc))
    assert states() == ["ok", "login expired"]
    assert not server.grants


def http_error(status, **headers):
    return urllib.error.HTTPError("", status, "", headers, io.BytesIO())


def later(monkeypatch, seconds):
    now = time.time() + seconds
    monkeypatch.setattr("claude_swap.codex.store.time.time", lambda: now)


def test_failed_check_keeps_the_last_reading_and_waits(store, server, monkeypatch):
    (store.home / "auth.json").write_bytes(chat(expires=int(time.time()) + 86400))
    store.add()
    assert states() == ["ok"]
    later(monkeypatch, 600)
    server.usage_error = http_error(429, **{"Retry-After": "120"})
    for _ in range(2):  # the second pass is still waiting
        view = views.snapshot(internal=True)
        assert view["accounts"][0]["usage"] == {"state": "rate limited"}
        rendered = views.text(view)
        assert "last read 10m ago (http-429)" in rendered and "5%" in rendered and "Plus" in rendered
    assert len(server.checks) == 2
    server.usage_error = None
    later(monkeypatch, 121)
    assert states() == ["ok"] and len(server.checks) == 3
    assert "last read" not in views.text(views.snapshot(internal=True))


def test_json_adds_plan_age_and_failure(store, pair, server, monkeypatch):
    base = {"number", "email", "alias", "workspace", "disabled", "label", "active", "usage"}
    windows = [{"usedPercent": 5, "seconds": 18000, "resetAt": None}]
    good = views.snapshot()["accounts"][1]
    assert set(good) - base == {"plan", "usageFetchedAt", "usageAgeSeconds"}
    assert good["usage"] == {"state": "ok", "windows": windows}
    assert good["plan"] == {"label": "Plus", "tier": "plus", "fetchedAt": good["usageFetchedAt"]}
    kept = {"plan", "lastGoodUsage", "lastGoodFetchedAt", "lastGoodAgeSeconds"}

    later(monkeypatch, 600)
    server.usage_error = TimeoutError()
    failed = views.snapshot()["accounts"][1]
    assert set(failed) - base == kept | {"usageError", "usageRetryAt"}
    assert failed["usage"] == {"state": "unavailable"} and failed["usageError"] == "timeout"
    assert failed["lastGoodUsage"] == {"windows": windows}
    assert failed["lastGoodFetchedAt"] == good["usageFetchedAt"] < failed["usageRetryAt"]
    assert 599 < failed["lastGoodAgeSeconds"] < 610

    later(monkeypatch, 60)
    (store.profile(pair[1].uid) / "auth.json").write_bytes(chat("two", expires=0))
    server.error = 400, {"error": "invalid_grant"}
    dead = views.snapshot()["accounts"][1]
    assert set(dead) - base == kept and dead["usage"] == {"state": "sign in again"}


def test_extra_limits_are_shown_like_per_model_limits(store, server, monkeypatch):
    from claude_swap.tui.widgets import account_card_text, mini_account_text

    (store.home / "auth.json").write_bytes(chat())
    store.add()
    reset = int(time.time()) + 6 * 86400
    server.usage_extra = {"additional_rate_limits": [
        {"limit_name": "codex_other", "metered_feature": "codex_other", "rate_limit": {
            "primary_window": {"used_percent": 100, "limit_window_seconds": 1800, "reset_at": reset},
            "secondary_window": {"used_percent": 88, "limit_window_seconds": 2592000, "reset_at": reset}}},
        {"limit_name": "no windows", "metered_feature": "x", "rate_limit": None},
        {"limit_name": "unreadable", "metered_feature": "y", "rate_limit": {"primary_window": 3}},
    ]}
    usage = views.snapshot()["accounts"][0]["usage"]
    assert usage["windows"] == [{"usedPercent": 5, "seconds": 18000, "resetAt": None}]
    assert usage["scoped"] == [
        {"name": "codex_other", "usedPercent": 100, "seconds": 1800, "resetAt": reset},
        {"name": "codex_other", "usedPercent": 88, "seconds": 2592000, "resetAt": reset}]
    view = views.snapshot(internal=True)
    acc = views.card(view["accounts"][0])
    for rendered in (views.text(view), views.text(view, status=True), account_card_text(acc, 110).plain):
        assert rendered.index("5h") < rendered.index("codex_other 30m") < rendered.index("codex_other 30d")
        assert "(!)" in rendered and "88%" in rendered and "pace" not in rendered
        assert "no windows" not in rendered and "unreadable" not in rendered
    assert "codex_other 30m (!)" in mini_account_text(acc, time.time()).plain


def test_dead_login_is_not_hidden_by_old_numbers(store, pair, server):
    assert states() == ["ok", "ok"]
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", expires=0))
    server.error = 400, {"error": "invalid_grant"}
    for _ in range(2):
        rendered = views.text(views.snapshot(internal=True)).split("office")[1]
        assert rendered.index("sign in again") < rendered.index("last seen 5% used")
        assert "5h" not in rendered
    assert server.checks.count("two") == 1 and len(server.grants) == 1


def notes(columns=80):
    """What each account shows in place of its usage, on every view that names it."""
    from claude_swap.tui.widgets import account_card_text, mini_account_text

    view = views.snapshot(internal=True)
    shown = []
    for row in view["accounts"]:
        acc = views.card(row)
        note = acc.usage.sentinel
        assert views.text(view).count(note) == 1
        assert note in account_card_text(acc, columns).plain and note in mini_account_text(acc, time.time()).plain
        assert max(map(len, views.text(view).splitlines())) <= columns
        shown.append(note)
    return shown


def test_a_dead_login_is_shown_with_the_command_that_works(store, pair, server, monkeypatch):
    server.error = 400, {"error": "invalid_grant"}
    (store.profile(pair[1].uid) / "auth.json").write_bytes(chat("two", refresh="dead", expires=0))
    signin(monkeypatch, store, api("test-only-key"), "key")
    (store.profile(store.accounts[2].uid) / "auth.json").unlink()
    (store.home / "auth.json").write_bytes(chat("one", refresh="dead", expires=0))
    store._note_renewal(Login.read(store.home), dead=True)
    assert notes(columns=60) == [
        "sign in again: codex login",
        "sign in again: cswap codex login 2",
        "sign in again: cswap codex login 3 --with-api-key",
    ]
    status = views.text(views.snapshot(status=True, internal=True), status=True)
    assert "  sign in again: codex login" in status.splitlines()
    assert [row["usage"] for row in views.snapshot()["accounts"]] == [{"state": "sign in again"}] * 3

    # Each command repairs its account. cswap's own refuses the login in use.
    with pytest.raises(CodexError, match="Already live"):
        signin(monkeypatch, store, chat("one"), target="1")
    (store.home / "auth.json").write_bytes(chat("one"))  # what a plain `codex login` leaves
    signin(monkeypatch, store, chat("two"), target="2")
    signin(monkeypatch, store, api("test-only-key"), target="3")
    assert states() == ["ok", "ok", "API key"]


def test_refused_login_waits_until_it_is_replaced(store, server):
    live = store.home / "auth.json"
    live.write_bytes(chat())
    store.add()
    server.usage_error = http_error(401)
    assert states() == states() == ["login expired"]
    assert len(server.checks) == 1
    server.usage_error = None
    live.write_bytes(chat(expires=int(time.time()) + 1000))
    assert states() == ["ok"]


def used(*percents, reset=None, seconds=(18000, 604800), **extra):
    return {"state": "ok", "windows": [
        {"usedPercent": percent, "seconds": length, "resetAt": reset}
        for percent, length in zip(percents, seconds)], **extra}


def test_list_marks_each_account_at_its_own_threshold(store, pair, monkeypatch, capsys):
    from claude_swap import printer

    monkeypatch.setattr(views, "fetch_usage", lambda login: used(10, 10))
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
    monkeypatch.setattr(printer, "colors_enabled", lambda: False)
    store.edit("2", "threshold", "50")
    invoke(monkeypatch, "codex", "list")
    rows = [line.split("┃")[0] for line in capsys.readouterr().out.splitlines() if "5h:" in line]
    assert len(rows) == 2 and len(rows[0]) > len(rows[1])


def slot_login(store, account):
    return store.profile(account.uid) / "auth.json"


@pytest.mark.parametrize("copy", ["live", "saved"])
def test_a_slot_with_another_accounts_login_can_be_repaired(store, pair, monkeypatch, copy):
    """Signing in as someone else inside ``cswap codex run`` leaves one there."""
    slot = slot_login(store, pair[1])
    if copy == "saved":
        saved = chat("three")
        third = signin(monkeypatch, store, saved, "third")
        slot.write_bytes(chat("three", refresh="newer"))
    else:
        slot.write_bytes(chat("one", refresh="newer"))
    with pytest.raises(CodexError, match="another account. Log in again with: cswap codex login 2$"):
        store.switch("2")
    with pytest.raises(CodexError, match="another account. Log in again with: cswap codex login 2$"):
        store.run("2", [])
    fresh = chat("two", refresh="fresh")
    assert signin(monkeypatch, store, fresh, target="2").uid == pair[1].uid
    assert slot.read_bytes() == fresh
    if copy == "saved":
        assert slot_login(store, third).read_bytes() == saved
    assert store.switch("2").uid == pair[1].uid


@pytest.mark.parametrize("owner", ["unknown", "signed out", "dead", "unreadable"])
def test_repair_and_remove_keep_the_only_copy_of_another_login(store, pair, monkeypatch, owner):
    slot, other = slot_login(store, pair[1]), chat("three", refresh="only-copy")
    if owner != "unknown":
        third = signin(monkeypatch, store, chat("three"), "third")
        if owner == "signed out":
            slot_login(store, third).unlink()
        elif owner == "dead":
            store._note_renewal(Login.read(store.profile(third.uid)), dead=True)
        else:
            slot_login(store, third).write_bytes(b"{")
    slot.write_bytes(other)
    number = "" if owner == "unknown" else " 3"
    says = rf"holds the only saved login of .*Nothing changed\. Save that one first with: cswap codex login{number}\. "
    asked = Mock(side_effect=AssertionError("no sign-in should start"))
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", asked)
        with pytest.raises(CodexError, match=says):
            store.login("2", "", None, None)
    with pytest.raises(CodexError, match=says):
        store.edit("2", "remove")
    assert slot.read_bytes() == other and not store.journal.exists()
    if owner == "unreadable":
        return
    # What the message says to do works.
    signin(monkeypatch, store, chat("three", refresh="own"), target=number.strip() or None)
    assert signin(monkeypatch, store, chat("two", refresh="fresh"), target="2").uid == pair[1].uid


def test_the_only_copy_is_checked_again_after_the_sign_in(store, pair, monkeypatch):
    slot, other = slot_login(store, pair[1]), chat("three", refresh="only-copy")
    real = Store._register

    def register(self, *args, **kwargs):
        slot.write_bytes(other)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Store, "_register", register)
    with pytest.raises(CodexError, match="holds the only saved login"):
        signin(monkeypatch, store, chat("two", refresh="fresh"), target="2")
    assert slot.read_bytes() == other


def test_remove_a_slot_with_a_login_that_is_saved_elsewhere(store, pair, monkeypatch):
    slot, live = slot_login(store, pair[1]), Login.read(store.home)
    slot.write_bytes(chat("one", refresh="newer"))
    # Stopped before the login was deleted: nothing happened yet, and the next command goes on.
    store._record_edit(pair[1], "remove")
    with store.locked():
        assert len(store.accounts) == 2 and not store.journal.exists()
    store.edit("2", "remove")
    assert not slot.exists() and Login.read(store.home) == live
    with store.locked():
        assert [a.uid for a in store.accounts] == [pair[0].uid]


def test_rotation_passes_over_a_slot_with_another_accounts_login(store, pair, monkeypatch):
    third = signin(monkeypatch, store, chat("three"), "third")
    slot_login(store, pair[1]).write_bytes(chat("one", refresh="newer"))
    assert store.switch().uid == third.uid
    assert [a.uid for a in store.skipped] == [pair[1].uid]


def test_remove_question_tells_accounts_with_one_email_apart(store, pair, monkeypatch):
    asked = []
    monkeypatch.setattr("builtins.input", lambda text: asked.append(text) or "n")
    invoke(monkeypatch, "codex", "remove", "office")
    assert asked == ["Remove Codex Account-2 (office, same@example.test [two])? [y/N] "]


def test_threshold_and_priority(store, pair, monkeypatch, capsys):
    def index():
        return {row["number"]: row for row in json.loads(store.index.read_text())}

    old = store.index.read_text()
    invoke(monkeypatch, "codex", "threshold", "office", "85")
    invoke(monkeypatch, "codex", "priority", "2", "3")
    assert (index()[2]["threshold"], index()[2]["priority"]) == (85.0, 3)
    # Older versions refuse an index with fields they don't know.
    assert not {"threshold", "priority"} & index()[1].keys()
    capsys.readouterr()
    invoke(monkeypatch, "codex", "threshold")
    out = capsys.readouterr().out
    assert "global default  90%" in out and "Codex Account-2  office  85%" in out and "Account-1" not in out
    invoke(monkeypatch, "codex", "priority")
    out = capsys.readouterr().out
    assert "Codex Account-1  personal  0" in out and "Codex Account-2  office  3" in out
    rows = views.snapshot(reuse_s=60)["accounts"]
    assert "threshold" not in rows[0] and rows[1]["threshold"] == 85.0 and "priority" not in rows[1]

    # They belong to the account: a new sign-in keeps them, removing it doesn't.
    signin(monkeypatch, store, chat("two", refresh="new"), target="office")
    assert (index()[2]["threshold"], index()[2]["priority"]) == (85.0, 3)
    store.edit("2", "remove")
    assert signin(monkeypatch, store, chat("two"), "office").threshold is None
    assert store.index.read_text() == old
    invoke(monkeypatch, "codex", "threshold", "2", "85")
    invoke(monkeypatch, "codex", "priority", "2", "3")
    invoke(monkeypatch, "codex", "threshold", "2", "--unset")
    invoke(monkeypatch, "codex", "priority", "2", "--unset")
    assert store.index.read_text() == old


@pytest.mark.parametrize("args, message", [
    (("threshold", "2", "30"), "between 40 and 99.9"), (("threshold", "2", "high"), "between 40 and 99.9"),
    (("priority", "2", "1001"), "between 0 and 1000"), (("priority", "2", "1.5"), "between 0 and 1000"),
    (("threshold", "2"), "specify a value or --unset"),
    (("priority", "2", "1", "--unset"), "specify a value or --unset"),
])
def test_rejected_threshold_or_priority_changes_nothing(store, pair, monkeypatch, capsys, args, message):
    before = store.index.read_bytes()
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "codex", *args)
    assert message in capsys.readouterr().err
    assert store.index.read_bytes() == before


@pytest.fixture
def usage(store, monkeypatch):
    """Saves one login per name, the first one live, each with the given usage."""
    def setup(**readings):
        for name in readings:
            if not store.index.exists():
                (store.home / "auth.json").write_bytes(chat(name))
                store.add(name)
            else:
                signin(monkeypatch, store, chat(name), name)
        monkeypatch.setattr(views, "fetch_usage", lambda login: readings[login.workspace])
    return setup


def test_usable_first_orders_like_claude(store, usage, monkeypatch, capsys):
    soon, late = int(time.time()) + 1830, int(time.time()) + 90000
    full = {"name": "extra", "usedPercent": 100, "seconds": 18000, "resetAt": late}
    usage(unknown={"state": "unavailable"}, endless=used(100), late=used(100, 100, reset=late),
          monthly=used(100, reset=soon, seconds=(2592000,)), free=used(99, 20, scoped=[full]))
    capsys.readouterr()
    invoke(monkeypatch, "codex", "list", "--usable-first", "--json")
    rows = json.loads(capsys.readouterr().out)["accounts"]
    assert [row["alias"] for row in rows] == ["free", "monthly", "late", "endless", "unknown"]
    assert [datetime.fromisoformat(row["usableAt"]).timestamp() if "usableAt" in row else None
            for row in rows] == [None, soon, late, None, None]
    invoke(monkeypatch, "codex", "list", "--usable-first")
    heads = [line for line in capsys.readouterr().out.splitlines() if "same@example.test" in line]
    assert ["usable in" in line for line in heads] == [False, True, True, False, False]
    assert "usable in 30m" in heads[1]
    invoke(monkeypatch, "codex", "list")
    assert "usable in" not in capsys.readouterr().out


@pytest.mark.parametrize("strategy, readings, disabled, picks", [
    ("best", dict(a=used(50), b=used(40), c=used(10, 90)), "", "b"),
    ("best", dict(a=used(50), b=used(50)), "", "already-best"),
    ("best", dict(a=used(50), b=used(60), c={"state": "unavailable"}), "", "usage-unavailable"),
    ("best", dict(a={"state": "unavailable"}, b=used(0)), "", "usage-unavailable"),
    ("best", dict(a=used(100), b=used(0, 100)), "", "candidates-exhausted"),
    ("best", dict(a=used(50), b=used(0), c=used(20)), "b", "c"),
    ("next-available", dict(a=used(0), b=used(100), c=used(99)), "", "c"),
    ("next-available", dict(a=used(0), b={"state": "unavailable"}, c=used(0)), "", "b"),
    ("next-available", dict(a=used(0), b=used(0, 100)), "", "candidates-exhausted"),
    ("next-available", dict(a=used(0), b=used(0)), "b", "no-valid-target"),
])
def test_switch_strategies(store, usage, monkeypatch, capsys, strategy, readings, disabled, picks):
    usage(**readings)
    if disabled:
        store.edit(disabled, "disable")
    capsys.readouterr()
    invoke(monkeypatch, "codex", "switch", "--strategy", strategy, "--json")
    result = json.loads(capsys.readouterr().out)
    assert result["strategy"] == strategy
    if len(picks) == 1:
        assert result["switched"] and result["to"]["workspace"] == picks
    else:
        assert not result["switched"] and result["reason"] == picks and result["to"]["workspace"] == "a"
    assert Login.read(store.home).workspace == result["to"]["workspace"]


def test_strategies_skip_accounts_a_switch_would_fail_on(store, usage, monkeypatch, capsys):
    usage(a=used(90), signedout=used(0), running=used(0), c=used(10))
    with store.locked():
        folders = {a.workspace: store.profile(a.uid) for a in store.accounts}
    (folders["signedout"] / "auth.json").unlink()
    (folders["running"] / "run.pid").write_text(str(os.getpid()))
    capsys.readouterr()
    for strategy in ("next-available", "best"):
        invoke(monkeypatch, "codex", "switch", "--strategy", strategy)
        assert Login.read(store.home).workspace == "c"
        store.switch("1")
    output = capsys.readouterr().out
    assert "Skipping Account-2 (re-login needed, run cswap codex login 2)" in output
    assert "Skipping Account-3 (open in `cswap codex run`)" in output
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "codex", "switch", "c", "--strategy", "best")


@pytest.mark.parametrize("args", [(), ("--strategy", "next-available"), ("--strategy", "best")])
@pytest.mark.parametrize("why", ["sign in again", "renewed login not saved"])
def test_switch_never_picks_a_login_known_to_be_dead(store, pair, server, monkeypatch, capsys, args, why):
    three = signin(monkeypatch, store, chat("three"), "three")
    if why == "sign in again":
        server.error = 400, {"error": "invalid_grant"}
    else:
        server.reply = {"id_token": jwt(sub="someone-else")}
    (store.profile(pair[1].uid) / "auth.json").write_bytes(chat("two", expires=0))
    assert states() == ["ok", why, "ok"]
    monkeypatch.setattr(views, "fetch_usage", lambda login: used(50 if login.uid == pair[0].uid else 5))
    capsys.readouterr()
    invoke(monkeypatch, "codex", "switch", *args, "--json")
    result = json.loads(capsys.readouterr().out)
    assert result["to"]["alias"] == "three" and Login.read(store.home).uid == three.uid
    assert result["warnings"] == ["Skipped Account-2 (re-login needed, run cswap codex login 2)"]

    # With no other account left, stay and say how to repair it.
    store.switch("1")
    store.edit("three", "disable")
    if args:
        invoke(monkeypatch, "codex", "switch", *args)
        said = capsys.readouterr().out
    else:
        with pytest.raises(SystemExit):
            invoke(monkeypatch, "codex", "switch")
        said = capsys.readouterr().err
    assert "Log in again with: cswap codex login 2" in said and "Switched" not in said
    assert Login.read(store.home).uid == pair[0].uid
    # Naming it still switches, and an expired login that wasn't refused is no reason to skip.
    if why == "sign in again":
        assert store.switch("2").uid == pair[1].uid
        store.switch("1")
    (store.profile(pair[1].uid) / "auth.json").write_bytes(chat("two", expires=1))
    assert store.switch().uid == pair[1].uid


@pytest.mark.parametrize("args", [(), ("--strategy", "next-available")])
def test_switch_can_pick_a_login_that_only_needs_saving(store, unsaved, monkeypatch, args):
    invoke(monkeypatch, "codex", "switch", *args)
    assert refresh_token(store.home) == "idle-next"


def test_token_status_names_each_login_without_its_token(store, pair, server, monkeypatch, capsys):
    signin(monkeypatch, store, api(), "key")
    server.error = 500, {}
    (store.profile(pair[1].uid) / "auth.json").write_bytes(chat("two", refresh="", expires=0))
    capsys.readouterr()
    invoke(monkeypatch, "codex", "list", "--token-status")
    lines = [line for line in capsys.readouterr().out.splitlines() if "login:" in line]
    assert len(lines) == 2 and "secret" not in str(lines) and "signature" not in str(lines)
    assert "live login: fresh, refresh token yes, expires" in lines[0] and "in 14m" in lines[0]
    assert "saved login: expired, refresh token no" in lines[1]
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "codex", "list", "--token-status", "--json")


def test_an_account_at_its_limit_is_asked_every_ten_minutes_and_at_its_reset(store, pair, monkeypatch):
    start = clock = float(int(time.time()))
    readings = {"one": used(100, 20, reset=start + 4 * 3600), "two": used(100, 20, reset=start + 900)}
    asked = {"one": [], "two": []}

    def fetch(login):
        asked[login.workspace].append(round((clock - start) / 60))
        return readings[login.workspace]

    monkeypatch.setattr(views, "fetch_usage", fetch)
    monkeypatch.setattr(views.time, "time", lambda: clock)
    for path in (store.home / "auth.json", store.profile(pair[1].uid) / "auth.json"):
        path.write_bytes(chat("one" if path.parent == store.home else "two", expires=int(start) + 9000))
    for minute in range(25):
        clock = start + minute * 60
        if minute == 15:
            readings["two"] = used(0, 20, reset=start + 5 * 3600)
        rows = views.snapshot(reuse_s=60, internal=True)["accounts"]
        # The reading decides until the next check: it never turns into "unknown" meanwhile.
        assert [views.availability(row).state for row in rows] == [
            "blocked", "blocked" if minute < 15 else "usable"]
    assert asked["one"] == [0, 10, 20]
    assert asked["two"] == [0, 10, *range(15, 25)]
    views.snapshot()  # `cswap codex list` and a refresh in the dashboard
    assert asked["one"] == [0, 10, 20, 24]


@pytest.mark.parametrize("reading", [used(99, 0), used(0), used(0, scoped=[
    {"name": "Spark", "usedPercent": 100, "seconds": 18000, "resetAt": None}])])
def test_other_accounts_are_asked_every_minute(store, pair, monkeypatch, reading):
    start = clock = time.time()
    fetch = Mock(return_value=reading)
    monkeypatch.setattr(views, "fetch_usage", fetch)
    monkeypatch.setattr(views.time, "time", lambda: clock)
    for minute in range(3):
        clock = start + minute * 60
        views.snapshot(reuse_s=60)
    assert fetch.call_count == 6


def test_reused_slot_never_shows_the_previous_account(store, pair, server, monkeypatch):
    assert states() == ["ok", "ok"]

    def replace_account():
        server.usage_during = lambda: None
        store.edit("2", "remove")
        assert signin(monkeypatch, store, chat("three"), "new").number == 2

    # Once between two checks, once while a check of the old account is running.
    server.usage_during = replace_account
    states()
    server.usage_error = OSError()
    row = views.snapshot(internal=True)["accounts"][1]
    assert row["alias"] == "new" and row["usage"] == {"state": "unavailable"}
    assert row["entry"].last_good is None
    assert "5%" not in views.text(views.snapshot(internal=True)).split("new")[1]


def test_combined_views_and_targeted_actions(store, monkeypatch, capsys):
    (store.home / "auth.json").write_bytes(api())
    invoke(monkeypatch, "codex", "add", "--alias", "work")
    signin(monkeypatch, store, api("test-only-2"), "home")
    capsys.readouterr()
    fake = Mock(sequence_file=store.index)
    fake.list_accounts.return_value = {"accounts": [{"number": "1"}], "schemaVersion": 1}
    fake.status.return_value = {"activeAccountNumber": "1"}
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock(return_value=fake))
    monkeypatch.setattr(cli, "load_update_settings", lambda _: Mock(check=False))
    for cmd in ("list", "status"):
        invoke(monkeypatch, cmd)
        output = capsys.readouterr().out
        assert output.index("Claude Code") < output.index("Codex") < output.index("work")
        assert ("home" in output) == (cmd == "list")
        if cmd == "list":
            invoke(monkeypatch, "list", "--usable-first", "--token-status")
            fake.list_accounts.assert_called_with(show_token_status=True, json_output=False, usable_first=True)
            assert "home" in capsys.readouterr().out
        assert "test-only" not in output
        invoke(monkeypatch, cmd, "--json")
        payload = json.loads(capsys.readouterr().out)
        assert payload["codex"]["activeAccountNumber"] == "1"
        assert "test-only" not in str(payload)
        invoke(monkeypatch, cmd, "--provider", "claude", "--json")
        claude = json.loads(capsys.readouterr().out)
        assert "codex" not in claude
        invoke(monkeypatch, "claude", cmd, "--json")
        assert json.loads(capsys.readouterr().out) == claude
        invoke(monkeypatch, "codex", cmd, "--json")
        assert json.loads(capsys.readouterr().out) == payload["codex"]
    invoke(monkeypatch, "switch", "--provider", "codex", "home")
    assert Login.read(store.home).raw == api("test-only-2")
    fake.switch_to.assert_not_called()
    invoke(monkeypatch, "switch", "home")
    fake.switch_to.assert_called_once()
    original = fake.switch_to.call_args
    fake.switch_to.reset_mock()
    invoke(monkeypatch, "claude", "switch", "home")
    assert fake.switch_to.call_args_list == [original]
    assert Login.read(store.home).raw == api("test-only-2")


def bars(text):
    """Where each bar starts and how wide it is."""
    return [(found.start(), len(found.group())) for line in text.splitlines()
            if (found := re.search("[━╸─┃┿┽┼]{5,}", line))]


@pytest.fixture
def both(store, server, mock_claude_config, sample_sequence_data, monkeypatch, capsys):
    """Runs ``cswap`` on a terminal with two Claude accounts and a Codex one, and
    returns what it printed for each service. ``claude`` and ``codex`` name one more
    weekly limit of the account in use."""
    from claude_swap import printer
    from claude_swap.switcher import ClaudeAccountSwitcher as Switcher

    (store.home / "auth.json").write_bytes(chat())
    store.add("work")
    sample_sequence_data["accounts"]["1"]["email"] = "test@example.com"
    seeded = Switcher()
    seeded._setup_directories()
    seeded._write_json(seeded.sequence_file, sample_sequence_data)
    login = json.dumps({"claudeAiOauth": {"accessToken": "test-only"}})
    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: True)
    monkeypatch.setattr(printer, "colors_enabled", lambda: False)
    monkeypatch.setattr(cli, "load_update_settings", lambda _: Mock(check=False))
    monkeypatch.setattr("claude_swap.switcher.get_running_instances", lambda: ([], []))
    monkeypatch.setattr(Switcher, "_read_credentials", lambda *_: login)
    monkeypatch.setattr(Switcher, "_read_account_credentials", lambda *_, **__: login)

    def reading(limit=None, used=34.0):
        resets_at = datetime.fromtimestamp(time.time() + 5 * 86400).astimezone().isoformat()
        week = {"pct": 60.0, "resets_at": resets_at}
        return views.UsageEntry(
            last_good={"five_hour": {"pct": used, "resets_at": resets_at}, "seven_day": week,
                       **({"scoped": [{"name": limit, **week}]} if limit else {})},
            fetched_at=time.time(), age_s=0)

    def run(command, claude=None, codex=None, columns=110):
        monkeypatch.setattr(Switcher, "_collect_usage_entries",
                            lambda *_, **__: {"1": reading(claude), "2": reading(used=12.0)})
        monkeypatch.setattr(Switcher, "_active_account_usage", lambda *_: (reading(claude), None))
        if codex:
            server.usage_extra = {"additional_rate_limits": [{"limit_name": codex, "rate_limit": {
                "primary_window": {"used_percent": 40, "limit_window_seconds": 604800}}}]}
        monkeypatch.setenv("COLUMNS", str(columns))
        capsys.readouterr()
        invoke(monkeypatch, *command.split())
        out = capsys.readouterr().out
        assert [line for line in out.splitlines() if len(line) > columns] == []
        return out.partition("\nCodex\n")[::2]

    return run


@pytest.mark.parametrize("command", ["list", "status"])
@pytest.mark.parametrize("claude, codex", [("Fable", None), (None, "GPT-5.3 Spark")])
def test_bars_of_both_services_line_up(both, command, claude, codex):
    above, below = map(bars, both(command, claude, codex))
    assert above and below and len({*above, *below}) == 1


def test_one_service_alone_keeps_its_own_label_column(both):
    alone, _ = both("list --provider claude", codex="GPT-5.3 Spark")
    assert {start for start, _ in bars(alone)} == {len("     ├ 5h: ")}
    codex, _ = both("codex list", claude="Fable and more words")
    assert {start for start, _ in bars(codex)} == {len("     ├ GPT-5.3 Spark 7d: ")}


def test_bars_line_up_only_where_both_fit(both):
    """At 80 columns, Claude's long rows leave no room for Codex's long label."""
    above, below = both("list", "Fable", "GPT-5.3 Spark", columns=80)
    assert {start for start, _ in bars(above)} == {len("     ├ Fable: ")}
    assert {start for start, _ in bars(below)} == {len("     ├ GPT-5.3 Spark 7d: ")}


def test_claude_is_listed_without_waiting_for_a_slow_codex_check(both, server, monkeypatch):
    """Codex answers once the Claude accounts are printed. Its bars still line up."""
    import concurrent.futures

    from claude_swap.switcher import ClaudeAccountSwitcher as Switcher

    printed, waits, real = threading.Event(), [], Switcher.list_accounts

    def no_answer_yet(futures, timeout):
        waits.append(timeout)
        return set(), set(futures)

    def list_accounts(self, **kwargs):
        real(self, **kwargs)
        printed.set()

    monkeypatch.setattr(concurrent.futures, "wait", no_answer_yet)
    monkeypatch.setattr(Switcher, "list_accounts", list_accounts)
    server.usage_during = lambda: printed.wait(30) or pytest.fail("Claude waited for Codex")
    above, below = map(bars, both("list", "Fable"))
    assert waits == [1]
    assert above and below and len({*above, *below}) == 1


def test_claude_is_listed_when_the_codex_view_breaks(both, monkeypatch, capsys):
    monkeypatch.setattr("claude_swap.codex.cli.snapshot", Mock(side_effect=RuntimeError("broken")))
    with pytest.raises(RuntimeError, match="broken"):
        both("list", "Fable")
    assert len(set(bars(capsys.readouterr().out))) == 1


@pytest.mark.parametrize("verb", ["config", "auto", "alias", "run", "rc"])
def test_claude_namespace_dispatch(monkeypatch, verb):
    handler = Mock()
    monkeypatch.setattr(cli, f"_{verb}_command", handler)
    args = ["work", "--", "--provider", "codex"] if verb in ("run", "rc") else []
    monkeypatch.setattr(cli.codex, "configured", lambda: pytest.fail("unexpected Codex lookup"))
    invoke(monkeypatch, "claude", verb, *args)
    if verb == "rc":
        handler.assert_called_once_with(verb, args)
    else:
        extra = {"codex_too": False} if verb == "auto" else {}
        handler.assert_called_once_with(args, **extra)


@pytest.mark.parametrize("verb", ["tui", "watch"])
def test_claude_namespace_interactive_views(monkeypatch, verb):
    run = Mock(return_value=0)
    monkeypatch.setattr("claude_swap.tui.run", run)
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock())
    monkeypatch.setattr(cli, "load_update_settings", lambda _: Mock(check=False))
    with pytest.raises(SystemExit) as exit_info:
        invoke(monkeypatch, "claude", verb)
    assert exit_info.value.code == 0
    assert run.call_args.kwargs["include_codex"] is False
    assert run.call_args.kwargs.get("start", "dashboard") == ("watch" if verb == "watch" else "dashboard")


def test_either_provider_can_fail(store, monkeypatch, capsys):
    (store.home / "auth.json").write_bytes(api())
    store.add("office")
    fake = Mock(sequence_file=store.index)
    fake.list_accounts.side_effect = ClaudeSwitchError("Claude unavailable")
    monkeypatch.setattr(cli, "ClaudeAccountSwitcher", Mock(return_value=fake))
    with pytest.raises(SystemExit):
        invoke(monkeypatch, "list", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["codex"]["accounts"][0]["alias"] == "office"
    fake.list_accounts.side_effect = None
    fake.list_accounts.return_value = {"accounts": ["claude"]}
    store.index.write_text("not json")
    invoke(monkeypatch, "list", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["accounts"] == ["claude"] and payload["codex"]["error"]


def test_api_key_login_uses_stdin_not_command_line(store, monkeypatch, capsys):
    key = "private-test-input"
    monkeypatch.setattr(sys, "stdin", io.StringIO(key + "\n"))
    monkeypatch.setenv("OPENAI_API_KEY", "ignored")

    def fake(cmd, *, input, env, cwd, text):
        assert "--with-api-key" in cmd and key not in str(cmd)
        assert input == key and "OPENAI_API_KEY" not in env
        (cwd / "auth.json").write_bytes(api(key))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake)
    invoke(monkeypatch, "codex", "login", "--with-api-key", "--alias", "api")
    assert not (store.home / "auth.json").exists()
    invoke(monkeypatch, "codex", "switch", "api", "--json")
    output = capsys.readouterr()
    assert key not in output.out + output.err + store.index.read_text()
    assert (store.home / "auth.json").read_bytes() == api(key)


def test_failed_login_index_update_preserves_old_credentials(store, pair, monkeypatch):
    profile = store.profile(pair[1].uid)
    original = Login.read(profile)
    monkeypatch.setattr(store, "_save", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        signin(monkeypatch, store, chat("two", refresh="replacement"), target="2")
    assert Login.read(profile) == original


def test_run_releases_stale_pid_and_copies_only_safe_settings(store, pair, monkeypatch):
    profile = store.profile(pair[1].uid)
    (profile / "run.pid").write_text("12345")
    monkeypatch.setattr("claude_swap.codex.running.is_pid_alive", lambda pid: False)
    (store.home / "config.toml").write_text('model = "custom"\n[mcp_servers.private]\nsecret = "hidden"\n')
    child = Mock(pid=12346)
    child.wait.return_value = child.poll.return_value = 0
    fake_codex(monkeypatch, Mock(return_value=child))
    assert store.run("office", []) == 0
    profile_config = (profile / "config.toml").read_text()
    assert "custom" in profile_config and "hidden" not in profile_config
    assert not (profile / "run.pid").exists()


@pytest.fixture
def other_process():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    yield child
    child.kill()
    child.communicate()


def test_open_session_is_described_until_it_ends(store, pair, monkeypatch, tmp_path, other_process):
    profile = store.profile(pair[1].uid)
    monkeypatch.chdir(tmp_path)
    running.enter(profile / "run.pid", other_process.pid)
    day = "2020-01-01T00:00:00Z"
    names = [{"id": "a", "thread_name": "older", "updated_at": day}]
    index = profile / "session_index.jsonl"
    index.write_text(json.dumps(names[0]) + "\n")
    with pytest.raises(CodexError) as refused:
        store.switch("office")
    first, second = str(refused.value).split("\n")
    assert first == (f"Account-2 (office) is open in `cswap codex run` (PID {other_process.pid}). "
                     "Exit that session first, then retry.")
    assert f"PID {other_process.pid}" in second and tmp_path.name in second and "started " in second
    assert '"older"' not in second  # a name from before this session
    names.append({"id": "b", "thread_name": "Fix the parser", "updated_at": "2999-01-01T00:00:00.123456789Z"})
    index.write_text("".join(json.dumps(name) + "\n" for name in names))
    with pytest.raises(CodexError, match='"Fix the parser"'):
        store.switch("office")
    other_process.kill()
    other_process.communicate()
    assert store.switch("office").uid == pair[1].uid


def test_reused_process_number_does_not_block(store, pair, other_process):
    file = store.profile(pair[1].uid) / "run.pid"
    entry = running.enter(file, other_process.pid)
    assert entry["start"] and store.is_running(pair[1].uid)
    file.write_text(json.dumps(entry | {"start": entry["start"] - 1000}))
    assert not store.is_running(pair[1].uid) and not file.exists()
    assert store.switch("office").uid == pair[1].uid


@pytest.mark.parametrize("platform, started, same", [
    ("darwin", 1000, True), ("darwin", 1119, True), ("darwin", 1121, False), ("darwin", 500, True),
    ("darwin", None, None), ("linux", 1000, True), ("linux", 1001, False), ("linux", None, None),
])
def test_process_is_compared_by_its_start(monkeypatch, platform, started, same):
    monkeypatch.setattr(running.sys, "platform", platform)
    clock, ticks = (started, None) if platform == "darwin" else (5, started and str(started))
    monkeypatch.setattr(running, "process_started_at", lambda pid: clock)
    monkeypatch.setattr(running, "process_start_ticks", lambda pid: ticks)
    assert running._same_process(77, 1000) is same


@pytest.mark.parametrize("content", ["0", "", "{", "[1]", "{}", "null", "true", '{"pid": 0}', '{"pid": 99999999999}',
                                     "own", "own, start unknown", "killed while starting"])
def test_account_stays_blocked_while_in_doubt(store, pair, monkeypatch, content):
    file = store.profile(pair[1].uid) / "run.pid"
    if content == "own":  # as cswap 0.4.0 wrote it
        content = str(os.getpid())
    elif content == "own, start unknown":
        content = json.dumps({"pid": os.getpid(), "start": None})
    elif content == "killed while starting":
        content = json.dumps(running.enter(file, os.getpid(), starting=True) | {"start": 1})
    file.write_text(content)
    fake_codex(monkeypatch, start := Mock(side_effect=AssertionError))
    for action in (lambda: store.switch("office"), lambda: store.run("office", []),
                   lambda: store.edit("office", "remove")):
        with pytest.raises(CodexError, match="may still be open") as refused:
            action()
        first = str(refused.value).split("\n")[0]
        assert "If there is none, delete " in first and first.endswith("run.pid")
    assert file.read_text() == content and not start.called
    file.unlink()
    assert store.switch("office").uid == pair[1].uid


def test_switch_during_the_start_waits_and_is_refused(store, pair, monkeypatch, other_process):
    popen, starting, waiting, refused = Mock(return_value=other_process), threading.Event(), threading.Event(), []

    def start(*args, **kwargs):
        starting.set()
        assert waiting.wait(10)
        time.sleep(0.3)
        assert not refused  # it waits for the lock and sees no half-written file
        return popen()

    def switch():
        assert starting.wait(10)
        waiting.set()
        try:
            Store().switch("office")
        except CodexError as exc:
            refused.append(str(exc))
        finally:
            other_process.kill()

    fake_codex(monkeypatch, start)
    thread = threading.Thread(target=switch)
    thread.start()
    store.run("office", [])
    thread.join(10)
    assert len(refused) == 1 and f"(PID {other_process.pid})" in refused[0]
    assert Login.read(store.home).uid == pair[0].uid and not store.is_running(pair[1].uid)


def test_session_that_could_not_be_entered_still_blocks(store, pair, monkeypatch):
    file = store.profile(pair[1].uid) / "run.pid"
    child = Mock(pid=12346)

    def wait():
        with pytest.raises(CodexError, match=rf"is open in .*PID {os.getpid()}"):
            Store().switch("office")
        return 0

    child.wait.side_effect, child.poll.return_value = wait, 0
    write = running.atomic_write_text

    def full(path, text, **kwargs):
        if '"pid": 12346' in text:
            raise OSError(28, "No space left on device")
        write(path, text, **kwargs)

    monkeypatch.setattr(running, "atomic_write_text", full)
    fake_codex(monkeypatch, Mock(return_value=child))
    assert store.run("office", []) == 0
    assert child.wait.called and not file.exists()


def test_interrupted_start_keeps_the_account_blocked(store, pair, monkeypatch):
    fake_codex(monkeypatch, Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        store.run("office", [])
    monkeypatch.setattr(running, "is_pid_alive", lambda pid: False)  # cswap has ended
    with pytest.raises(CodexError, match="may still be open.*delete .*run.pid"):
        store.run("office", [])


def test_failed_codex_login_never_activates_or_leaves_scratch_files(store, pair, monkeypatch):
    before = Login.read(store.home)
    monkeypatch.setattr(subprocess, "run", Mock(return_value=Mock(returncode=1)))
    with pytest.raises(CodexError, match="cancelled"):
        store.login(None, "", "--device-auth", None)
    assert Login.read(store.home) == before
    assert not list(store.root.glob("signin-*"))


@pytest.mark.parametrize("status", [False, True])
@pytest.mark.parametrize("tty,width,bars", [(True, 120, True), (True, 35, False), (False, 120, False)])
def test_codex_usage_uses_claude_layout(store, pair, monkeypatch, status, tty, width, bars):
    from claude_swap import printer
    from claude_swap.usage_bars import BAR_FILLED

    monkeypatch.setattr(printer, "stdout_is_terminal", lambda: tty)
    monkeypatch.setattr(printer, "colors_enabled", lambda: False)
    monkeypatch.setenv("COLUMNS", str(width))
    reset = int(time.time()) + 3600
    reading = {"state": "ok", "plan": "Plus", "windows": [
        {"seconds": 604800, "usedPercent": 74, "resetAt": reset + 3 * 86400},
        {"seconds": 18000, "usedPercent": 39, "resetAt": reset},
    ]}
    monkeypatch.setattr(views, "fetch_usage", lambda _: reading)
    view = views.snapshot(status=status, internal=True)
    rendered = views.text(view, status=status)
    assert rendered.index("├ 5h:") < rendered.index("└ 7d:")
    assert (BAR_FILLED in rendered) == bars
    assert "39%" in rendered and "74%" in rendered and "resets" in rendered
    if status:
        assert "Status: Account-1" in rendered and "Total managed accounts: 2" in rendered
        assert "office" not in rendered
    else:
        assert "Accounts:" in rendered and "· Plus" in rendered
        assert ("[ACTIVE]" if bars else "(active)") in rendered
    public = views.snapshot(status=status)
    assert "uid" not in public["accounts"][0]
    assert set(public["accounts"][0]["usage"]) == {"state", "windows"}


def test_custom_duration_and_passed_reset_in_all_views(store, pair, monkeypatch):
    from claude_swap.tui.widgets import account_card_text, mini_account_text

    reading = {"state": "ok", "windows": [
        {"seconds": 86400, "usedPercent": 57, "resetAt": None},
        {"seconds": 18000, "usedPercent": 98, "resetAt": int(time.time()) - 60},
    ]}
    monkeypatch.setattr(views, "fetch_usage", lambda _: reading)
    view = views.snapshot(internal=True)
    acc = views.card(view["accounts"][0])
    for rendered in (views.text(view), account_card_text(acc, 110).plain,
                     mini_account_text(acc, time.time()).plain):
        assert "1d" in rendered and "57%" in rendered
        assert "5h" in rendered and "98%" not in rendered and "7d" not in rendered


@pytest.mark.parametrize("restart", [False, True])
def test_daemon_switch_json_requires_explicit_restart(store, pair, monkeypatch, capsys, restart):
    from claude_swap.codex import daemon

    monkeypatch.setattr(daemon, "running", lambda: True)
    fake = Mock()
    monkeypatch.setattr(daemon, "restart", fake)
    args = ["--restart-daemon"] if restart else []
    invoke(monkeypatch, "codex", "switch", "office", "--json", *args)
    payload = json.loads(capsys.readouterr().out)
    assert payload["daemonRestarted"] is restart
    if restart:
        fake.assert_called_once_with(pair[1].uid)
    else:
        fake.assert_not_called()
        assert "--no-daemon" in payload["warning"]


def test_daemon_restart_rechecks_selection(store, pair, monkeypatch):
    from claude_swap.codex import daemon

    start = Mock()
    command = start.return_value
    command.wait.return_value = 0
    monkeypatch.setattr(subprocess, "Popen", start)
    with pytest.raises(CodexError, match="changed"):
        daemon.restart(pair[1].uid)
    start.assert_not_called()
    daemon.restart(pair[0].uid)
    assert start.call_args.args[0] == ["codex", "app-server", "daemon", "restart"]
    assert command.wait.call_args.args[0] > 300  # the longest Codex can wait for a turn
    command.wait.side_effect = subprocess.TimeoutExpired("codex", 1)
    with pytest.raises(CodexError, match="may be stopped. Run `codex app-server daemon restart`"):
        daemon.restart(pair[0].uid)
    command.kill.assert_not_called()  # it may still finish


def test_daemon_warning_preserves_disk_identity(store, pair, monkeypatch):
    monkeypatch.setattr("claude_swap.codex.daemon.may_be_stale", lambda: True)
    monkeypatch.setattr(views, "fetch_usage", lambda _: {"state": "unavailable"})
    view = views.snapshot(status=True, internal=True)
    assert view["activeAccountNumber"] == "1"
    assert "--no-daemon" in views.text(view, status=True)


@pytest.mark.parametrize("answer, expected", [("y", True), ("n", False), ("", False)])
def test_interactive_restart_is_opt_in(store, pair, monkeypatch, capsys, answer, expected):
    from claude_swap.codex import daemon, views

    monkeypatch.setattr(daemon, "running", lambda: True)
    restart = Mock()
    monkeypatch.setattr(daemon, "restart", restart)
    monkeypatch.setattr(views, "fetch_usage", lambda _: {"state": "unavailable"})
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    prompts = []

    def reply(message):
        prompts.append(message)
        assert Login.read(store.home).uid == pair[1].uid
        restart.assert_not_called()
        return answer

    monkeypatch.setattr("builtins.input", reply)
    invoke(monkeypatch, "codex", "switch", "office")
    assert prompts == [f"{daemon.PROMPT} [y/N] "]
    assert Login.read(store.home).uid == pair[1].uid
    if expected:
        restart.assert_called_once_with(pair[1].uid)
    else:
        restart.assert_not_called()
        assert "--no-daemon" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="Windows can't tell the age of the server")
def test_server_note_only_when_it_may_have_another_account(store, pair, monkeypatch):
    def login(workspace, lasts=3600):
        doc = json.loads(chat(workspace))
        doc["tokens"]["access_token"] = jwt(exp=int(time.time()) + lasts, **{"https://api.openai.com/auth": {
            "chatgpt_user_id": "user", "chatgpt_account_id": workspace}})
        return json.dumps(doc).encode()

    asked = []
    held = Login.parse(login("one")).access

    class Server:
        def __init__(self, until):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

        def open(self):
            if held is OSError:
                raise OSError

        def call(self, *_args, **_params):
            asked.append(held)
            return {"authToken": held}

    def noted():
        return "warning" in views.snapshot()

    def write(raw):
        time.sleep(0.02)  # the clock of file times is coarse
        (store.home / "auth.json").write_bytes(raw)

    socket = store.home / "socket"
    monkeypatch.setattr(views, "fetch_usage", lambda _: used(1, 2))
    monkeypatch.setattr(activity, "_Server", Server)
    monkeypatch.setattr(activity, "socket_path", lambda home: socket)
    monkeypatch.setattr(type(socket), "is_socket", type(socket).is_file)
    assert not noted()  # no server
    write(login("one"))
    time.sleep(0.02)
    socket.touch()
    assert not noted() and not asked  # the server has read this file
    write(login("one", lasts=7200))
    assert not noted() and not noted() and len(asked) == 1  # a renewal
    invoke(monkeypatch, "codex", "switch", "2", "--json")
    assert noted() and noted() and len(asked) == 2
    held = None  # signed out, or its login was refused
    write(login("two"))
    assert noted() and len(asked) == 3
    held = OSError  # no answer
    write(login("two"))
    assert noted() and noted()
    held = Login.parse(login("two")).access
    assert not noted() and len(asked) == 4
    write(login("two", lasts=60))  # asking now could start a renewal
    assert noted() and len(asked) == 4


@pytest.mark.parametrize("stale", [False, True])
def test_switch_to_the_login_in_use(store, pair, monkeypatch, capsys, stale):
    from claude_swap.codex import daemon

    monkeypatch.setattr(daemon, "running", lambda: True)
    monkeypatch.setattr(daemon, "may_be_stale", lambda: stale)
    monkeypatch.setattr(daemon, "restart", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda message: prompts.append(message) or "n")
    invoke(monkeypatch, "codex", "switch", "personal")
    out = capsys.readouterr().out
    assert "Already on" in out and "Switched to" not in out and "Selected" not in out
    assert bool(prompts) is stale and ("--no-daemon" in out) is stale
    invoke(monkeypatch, "codex", "switch", "personal", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["daemonRestarted"] is False and ("warning" in payload) is stale


def test_unrecognized_switch_option_never_rotates_credentials(store, pair, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, "codex", "switch", "office", "--hot-reload")
    assert exc.value.code == 2
    assert Login.read(store.home).uid == pair[0].uid
    assert Login.read(store.profile(pair[1].uid)).uid == pair[1].uid


@pytest.mark.parametrize("args", [["logout"], ["login"], ["app-server"], ["--daemon"],
                                  ["exec", "-c", "x=y"], ["exec", "--remote=example"]])
def test_run_rejects_non_session_commands(store, pair, monkeypatch, args):
    child = Mock()
    fake_codex(monkeypatch, child)
    with pytest.raises(CodexError, match="exec"):
        store.run("2", args)
    child.assert_not_called()


@pytest.mark.parametrize("action", ["switch", "remove", "recover"])
def test_saved_writer_lock_preserves_login(store, pair, action):
    one, two = pair
    if action == "recover":
        store.journal.write_text(json.dumps({"from": one.uid, "to": two.uid}))
    profile = store.profile(two.uid if action == "remove" else one.uid)
    with FileLock(profile / "auth.lock"), pytest.raises(LockError):
        if action == "remove":
            store.edit("2", "remove")
        else:
            store.switch("2")
    assert Login.read(store.home).uid == one.uid
    assert Login.read(store.profile(two.uid)).uid == two.uid


@pytest.mark.parametrize("action", ["register", "remove"])
def test_recover_interrupted_index_write(store, pair, monkeypatch, action):
    with monkeypatch.context() as patch:
        patch.setattr(store, "_save", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            if action == "register":
                signin(patch, store, chat("extra"))
            else:
                store.edit("2", "remove")
    assert store.journal.exists()
    with store.locked():
        assert not store.journal.exists()
        assert len(store.accounts) == (3 if action == "register" else 1)
        for account in store.accounts[1:]:
            assert Login.read(store.profile(account.uid)).uid == account.uid


@pytest.mark.parametrize("field", ["id_token", "access_token"])
def test_reject_conflicting_workspaces(store, field):
    doc = json.loads(chat())
    doc["tokens"][field] = jwt(sub="user", **{"https://api.openai.com/auth": {
        "chatgpt_account_id": "another"}})
    (store.home / "auth.json").write_text(json.dumps(doc))
    with pytest.raises(CodexError, match="Conflicting"):
        store.add()
    assert not store.index.exists()


def test_purge_refuses_nested_codex_home(store):
    switcher = Mock(backup_dir=store.home.parent)
    with pytest.raises(ClaudeSwitchError, match="CODEX_HOME"):
        cli.ClaudeAccountSwitcher.purge(switcher)


def test_failed_usage_does_not_echo_provider_body(store, pair, monkeypatch, capsys, caplog):
    def unavailable(*args, **kwargs):
        raise urllib.error.HTTPError(args[0].full_url, 403, "private-marker", {},
                                     io.BytesIO(b"private-marker"))

    opener = Mock()
    opener.open.side_effect = unavailable
    monkeypatch.setattr(views.urllib.request, "build_opener", lambda _: opener)
    for flags in ([], ["--json"]):
        invoke(monkeypatch, "codex", "list", *flags)
        out = capsys.readouterr()
        rendered = out.out + out.err + caplog.text
        assert "private-marker" not in rendered
        assert "secret-refresh" not in rendered
        assert Login.read(store.home).access not in rendered
    assert opener.open.call_count >= 2
