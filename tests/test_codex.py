"""Codex fixtures contain only synthetic credentials, never a real Codex home."""

import base64
import io
import json
import os
import subprocess
import sys
import time
import types
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

from claude_swap import cli
from claude_swap.codex import CodexError, refresh, views
from claude_swap.codex.auth import Login
from claude_swap.codex.store import Store
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.fsutil import atomic_write_bytes
from claude_swap.locking import FileLock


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


@pytest.fixture
def store(temp_home, monkeypatch):
    monkeypatch.setattr("claude_swap.codex.daemon.running", lambda: False)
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
                with pytest.raises(CodexError, match="running"):
                    operation()
            (profile / "auth.json").write_bytes(refreshed)
            return 42

        def poll(self):
            return 42

    monkeypatch.setattr(subprocess, "Popen", Child)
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


def test_login_in_use_is_left_to_codex(store, pair, server):
    live = store.home / "auth.json"
    live.write_bytes(expired := chat("one", expires=0))
    assert states() == ["login expired", "ok"]
    for status in (False, True):
        row = views.snapshot(status=status)["accounts"][0]
        assert row["usage"] == {"state": "login expired", "note": "run codex to renew it"}
        shown = views.text(views.snapshot(status=status, internal=True), status=status)
        assert "login expired, run codex to renew it" in shown
    assert live.read_bytes() == expired

    # A switch between the check and the renewal puts a saved login in use.
    idle = store.profile(pair[1].uid) / "auth.json"
    idle.write_bytes(chat("two", expires=0))
    seen = Login.read(idle.parent)
    store.switch("office")
    assert Store().renew(seen) is None
    assert not server.grants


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
        monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            store.run("office", [])
    assert refresh_token(home) == "idle-next" and server.grants == ["idle"]
    assert "idle-next" not in (unsaved / "renewal.json").read_text()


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


def test_claudex_swap_does_not_offer_or_install_upstream_updates(monkeypatch, capsys):
    from claude_swap import update_check

    monkeypatch.setattr(update_check, "_detect_install_method", lambda: pytest.fail("upstream updater"))
    assert update_check.check_for_update("0.1.0") is None
    assert update_check.run_self_upgrade() == 0
    assert "claudex-swap" in capsys.readouterr().out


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
        handler.assert_called_once_with(args)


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
    monkeypatch.setattr("claude_swap.codex.store.is_pid_alive", lambda pid: False)
    (store.home / "config.toml").write_text('model = "custom"\n[mcp_servers.private]\nsecret = "hidden"\n')
    child = Mock(pid=12346)
    child.wait.return_value = child.poll.return_value = 0
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    assert store.run("office", []) == 0
    profile_config = (profile / "config.toml").read_text()
    assert "custom" in profile_config and "hidden" not in profile_config
    assert not (profile / "run.pid").exists()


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
    monkeypatch.setattr(subprocess, "Popen", child)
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
