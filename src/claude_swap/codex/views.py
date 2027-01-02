"""Codex snapshots for the terminal and Textual.

Codex's ChatGPT backend uses /wham/usage. Send only a workspace's access
bearer to that fixed HTTPS origin, never a refresh token or API key. This is
an internal endpoint; an unknown response is not a zero-usage reading.
Field names are those of openai/codex rust-v0.179.0 (codex-backend-openapi-models).

Readings and failed checks are kept in .cswap/usage.json by the store Claude
accounts use, so a failure leaves the last numbers in place and holds off the
next request. A row belongs to an account ID, not to a slot number.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from http.client import HTTPException

from claude_swap import oauth, paths, printer
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.json_output import USAGE_API_KEY, usage_failure_fields, usage_freshness_fields
from claude_swap.models import AccountPolicy, AccountSnapshot, org_tag_shown
from claude_swap.poll_policy import EXHAUSTED_INTERVAL_S
from claude_swap.settings import load_settings, load_ui_settings
from claude_swap.usage_store import FetchRecord, UsageEntry, UsageStore

from . import daemon, proxy
from .auth import Login, check_storage
from .refresh import NO_MATCH, DeadLogin, Unsaved
from .store import Account, Store

REUSE_S = 60  # how long the dashboard shows a reading before asking again
_REFUSED_WAIT_S = 60  # before asking again with a login the server refused
_FAILURES = {"http-429": "rate limited"}  # any other failed request is "unavailable"
_CHECK_FAILED = ("unavailable", *_FAILURES.values())
ALL_WINDOWS = ("all",)  # for oauth's functions: judge every window ``limits`` returns


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fingerprint(login: Login) -> str:
    return hashlib.sha256(login.access.encode()).hexdigest()


def _windows(limits: dict) -> list[dict]:
    reported = [w for w in (limits.get("primary_window"), limits.get("secondary_window")) if w]
    windows = []
    for window in reported:
        used = window["used_percent"]
        seconds = window["limit_window_seconds"]
        reset = window.get("reset_at")
        if type(used) not in (float, int) or not 0 <= used <= 100:
            continue
        if type(seconds) is not int or seconds <= 0:
            continue
        windows.append({"usedPercent": used, "seconds": seconds,
                        "resetAt": reset if type(reset) is int else None})
    if reported and not windows:
        raise ValueError("unreadable windows")
    return windows


def _scoped(extra: object) -> list[dict]:
    """The windows of ``additional_rate_limits``, each with its limit's name.
    One that can't be read is left out; the main limits still count."""
    windows = []
    for limit in extra if isinstance(extra, list) else ():
        with suppress(ValueError, TypeError, KeyError, AttributeError):
            name = limit["limit_name"]
            if name.isprintable() and 0 < len(name) <= 40:
                windows += [{"name": name, **w} for w in _windows(limit["rate_limit"] or {})]
    return windows


def fetch_usage(login: Login) -> dict:
    """One check: a ``state``, with the reading or, if the request failed, its ``error``."""
    if not login.access:
        return {"state": "API key"}
    if login.expired:
        return {"state": "login expired"}
    retry_after = None
    try:
        request = urllib.request.Request(
            "https://chatgpt.com/backend-api/wham/usage",
            headers={"Authorization": f"Bearer {login.access}",
                     "ChatGPT-Account-Id": login.workspace, "Accept": "application/json"},
        )
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=4) as response:
            payload = json.loads(response.read(512 * 1024))
        windows = _windows(payload["rate_limit"] or {})
        scoped = _scoped(payload.get("additional_rate_limits"))
        if not windows and not scoped:
            return {"state": "unavailable"}  # answered: no limits to show
        reading = {"state": "ok", "windows": windows}
        if scoped:
            reading["scoped"] = scoped
        plan = payload.get("plan_type")
        if isinstance(plan, str) and plan.isprintable() and len(plan) <= 40:
            reading["plan"] = plan
        return reading
    except urllib.error.HTTPError as exc:
        error, retry_after = oauth._classify_usage_error(exc)
        exc.close()
        if exc.code == 401:
            return {"state": "login expired", "refused": _fingerprint(login)}
    except (OSError, HTTPException) as exc:
        error, _ = oauth._classify_usage_error(exc)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        error = "bad-response"
    return {"state": _FAILURES.get(error, "unavailable"), "error": error, "retryAfter": retry_after}


def _usage(login: Login) -> dict:
    store = Store()
    # An unsaved renewal has spent this login, so don't ask with it again.
    reading = {"state": "login expired"} if store.is_unsaved(login) else fetch_usage(login)
    if reading["state"] != "login expired":
        return reading
    try:
        renewed = store.renew(login)
    except DeadLogin:
        return {"state": "sign in again"}
    except Unsaved as exc:
        return {"state": "renewed login not saved", "note": exc.note}
    except (ClaudeSwitchError, OSError):
        renewed = None  # in use or locked; its owner renews it
    if renewed:
        return fetch_usage(renewed)
    return reading | {"note": _expired_note(store, login)}


def _expired_note(store: Store, login: Login) -> str:
    """What renews the login in use if cswap couldn't get that done."""
    if store.is_left_to_codex(login):
        return "your open Codex renews it with the next message"
    return "run codex to renew it"


def _outcome(reading: dict) -> FetchRecord:
    """What to store. Login states are worked out again on every pass."""
    state = reading["state"]
    if state == "ok":
        return FetchRecord(usage={k: v for k, v in reading.items() if k != "state"})
    if "error" in reading:
        return FetchRecord(error=reading["error"], retry_after_s=reading["retryAfter"])
    if state == "unavailable":
        return FetchRecord()
    return FetchRecord(sentinel=state, rejected_fp=reading.get("refused"))


def _settled(entry: UsageEntry, login: Login, reuse_s: float) -> str | None:
    """The state to show without another request, or None to ask."""
    now = time.time()
    since_attempt = now - (entry.last_attempt_at or 0)
    if entry.rejected_fingerprint and entry.rejected_fingerprint == _fingerprint(login):
        return "login expired" if since_attempt < _REFUSED_WAIT_S else None
    if entry.in_backoff(now):
        return _FAILURES.get(entry.last_error, "unavailable")
    if login.expired:
        return "login expired" if since_attempt < reuse_s else None
    if entry.last_error or entry.fetched_at is None or now - entry.fetched_at >= reuse_s:
        waits = reuse_s and not entry.last_error and entry.next_poll_at and now < entry.next_poll_at
        return "ok" if waits else None
    return "ok" if entry.last_good else "unavailable"


def _next_check(reading: dict | None, now: float) -> float | None:
    """When to ask again about an account at its limit, as for Claude's: in ten minutes,
    because a limit can be lifted early, or at its reset if that is sooner. None for others.
    Until then the store lets decisions use the reading."""
    row = {"usage": {"state": "ok"}, "entry": UsageEntry(last_good=reading, age_s=0.0)}
    available = availability(row)
    if available.state != "blocked":
        return None
    return min(now + EXHAUSTED_INTERVAL_S, available.resets_ts or math.inf)


def _show(row: dict, state: str, entry: UsageEntry, note: str | None = None) -> None:
    row["entry"] = entry
    row["usage"] = {"state": state}
    if note and (row["active"] or state != "login expired"):
        row["usage"]["note"] = note
    if state == "ok":
        row["usage"] |= _limits(entry.last_good)


def _limits(reading: dict) -> dict:
    return {k: v for k, v in reading.items() if k in ("windows", "scoped")}


def _plan_label(plan: str) -> str:
    return plan.replace("_", " ").title()


def signed_out(row: dict) -> bool:
    """Whether only a new sign-in makes this account usable again."""
    usage = row["usage"]
    return usage["state"] == "sign in again" or usage.get("note") == NO_MATCH


def _sign_in_again(row: dict) -> str:
    """What to run for an account that is ``signed_out``. ``cswap codex login`` leaves
    the login in use alone, so that one is replaced by Codex itself."""
    if row["active"]:
        command = "codex login"
    else:
        command = f"cswap codex login {row['number']}" + ("" if row["workspace"] else " --with-api-key")
    why = "renewed login doesn't match, " if row["usage"].get("note") == NO_MATCH else ""
    return f"{why}sign in again: {command}"


def limits(row: dict) -> dict | None:
    """The main limits in Claude's shape, or None when they can't be judged: the
    login needs a new sign-in, or the reading is too old to act on. Every main
    window counts, whatever its length. Named extra limits don't."""
    if row["usage"]["state"] not in ("ok", *_CHECK_FAILED):
        return None
    reading = row["entry"].decision_value()
    if not isinstance(reading, dict):
        return None
    windows = _measurement({"windows": reading["windows"]})
    return {**windows, "scoped": windows.get("other_windows", [])}


def availability(row: dict) -> oauth.Availability:
    return oauth.account_availability(limits(row), time.time(), ALL_WINDOWS)


def _by_availability(rows: list[dict]) -> list[dict]:
    """``rows`` in the order of Claude's ``--usable-first``."""
    from claude_swap.switcher import _usable_first

    judged = {row["number"]: availability(row) for row in rows}
    return [row for _, row in _usable_first([(row["number"], row) for row in rows], judged)]


def _json_fields(state: str, entry: UsageEntry) -> dict:
    """Plan, age and failure, under the names Claude's rows use."""
    fields = {}
    if reading := entry.last_good:
        age = usage_freshness_fields(entry.fetched_at, entry.age_s)
        if plan := reading.get("plan"):
            fields["plan"] = {"label": _plan_label(plan), "tier": plan,
                              "fetchedAt": age["usageFetchedAt"]}
        if state == "ok":
            fields |= age
        else:
            fields |= {"lastGoodUsage": _limits(reading),
                       "lastGoodFetchedAt": age["usageFetchedAt"],
                       "lastGoodAgeSeconds": age["usageAgeSeconds"]}
    if state in _CHECK_FAILED:  # a login state is its own reason
        fields |= usage_failure_fields("unavailable", entry.last_error, entry.backoff_until)
    return fields


def _ask(pending: list[tuple[dict, Login]], cache: UsageStore, identities: dict) -> None:
    # Claim first: with a store that can't be written, nothing would hold off the next request.
    claims = cache.claim([row["number"] for row, login in pending if login.access], identities)
    with ThreadPoolExecutor(max_workers=4) as workers:
        readings = list(workers.map(_usage, (login for _, login in pending)))
    outcomes = {row["number"]: _outcome(reading) for (row, _), reading in zip(pending, readings)}
    now = time.time()
    with suppress(ClaudeSwitchError, OSError):
        cache.record(outcomes, identities, claims, {
            number: (_next_check(outcome.usage, now), None) for number, outcome in outcomes.items()})
    stored = cache.entries(identities)
    for (row, _), reading in zip(pending, readings):
        outcome, entry = outcomes[row["number"]], stored[row["number"]]
        if outcome.error:
            entry = replace(entry, last_error=outcome.error)
        elif not outcome.sentinel:
            entry = UsageEntry(last_good=outcome.usage, fetched_at=now, age_s=0.0)
        _show(row, reading["state"], entry, reading.get("note"))


ACCOUNT_KEYS = ("number", "email", "alias", "workspace", "disabled", "label")


def account_info(account: Account) -> dict:
    info = {"number": str(account.number), "email": account.email or None,
            "alias": account.alias or None, "workspace": account.workspace or None,
            "disabled": account.disabled, "label": account.label}
    if account.threshold is not None:
        info["threshold"] = account.threshold
    return info


def snapshot(*, status: bool = False, reuse_s: float = 0, internal: bool = False,
             usable_first: bool = False, ask_proxy: bool = True) -> dict:
    """The accounts and their usage, and which one the proxy uses if one is set up."""
    answer = proxy.ask(Store().root, reuse=reuse_s > 0) if ask_proxy and not status else None
    result = _snapshot(status, reuse_s, internal)
    if answer:
        mark_proxy(result, answer(), internal)
    if usable_first:
        result["accounts"] = _by_availability(result["accounts"])
    return _finish(result, internal, status)


def mark_proxy(result: dict, answer: proxy.Answer, internal: bool) -> None:
    """Add the proxy's side to the accounts, and its reading of their limits where that
    is the newer one. Without an answer its side is unknown: None."""
    known, there = answer.state == "ok", answer.accounts
    matched = set()
    selected = None
    numbers, names = {}, {}
    for row in result["accounts"]:
        account = there.find(row["email"], row["workspace"])
        row["onProxy"] = account is not None if known else None
        row["proxyActive"] = (account is not None and account.id == there.selected) if known else None
        if row["proxyActive"]:
            selected = row["number"]
        logins = [a for a in there.accounts if a.is_same(row["email"], row["workspace"])]
        if read := [a for a in logins if a.usage]:
            _show_newer(row, max(read, key=lambda a: a.usage.read_at))
        same = {a.id for a in logins}
        matched |= same
        numbers |= dict.fromkeys(same, row["number"])
        names |= dict.fromkeys(same, row["label"])
    move = there.last_move
    result["proxy"] = {"state": answer.state, "selected": selected,
                       "selectedOnlyOnProxy": there.selected is not None and selected is None,
                       "auto": there.auto, "lastAutoSwitch": move and {
                           "from": numbers.get(move.source), "to": numbers.get(move.target),
                           "at": move.at or None, "reason": move.reason or None}}
    if internal:
        result["proxyNote"] = answer.note
        others = [a for a in there.accounts if a.id not in matched]
        names |= {a.id: _proxy_label(a, others) for a in others}
        result["proxyAuto"] = proxy_auto(there, names)
        result["proxyOnly"] = [{"id": a.id, "email": _proxy_label(a, others), "active": a.id == there.selected,
                                "identity": (a.email, a.workspace),
                                "card": _proxy_card(a, _proxy_label(a, others), a.id == there.selected)
                                if a.usage else None} for a in others]


def _entry(account: proxy.ProxyAccount) -> UsageEntry:
    usage = account.usage
    return UsageEntry(last_good={"windows": usage.windows, "plan": account.plan},
                      fetched_at=usage.read_at, age_s=max(0.0, time.time() - usage.read_at))


def _show_newer(row: dict, account: proxy.ProxyAccount) -> None:
    """Show the proxy's reading if cswap's own is older. Both are of the same limits.
    Only the display uses it: it isn't stored, and auto-switching never asks a proxy."""
    own, theirs = row["entry"], _entry(account)
    if own.fetched_at is not None and own.fetched_at >= theirs.fetched_at:
        return
    reading, current = theirs.last_good, row["usage"]["state"] == "ok"
    if own.last_good:
        # The proxy has no named extra limits. Keep cswap's while they are current.
        reading = {k: v for k, v in own.last_good.items() if k != "scoped" or current} | {
            "windows": reading["windows"]}
    row["entry"] = replace(own, last_good=reading, fetched_at=theirs.fetched_at, age_s=theirs.age_s)
    if current:
        row["usage"] = {**row["usage"], "windows": reading["windows"]}


def _proxy_card(account: proxy.ProxyAccount, label: str, active: bool) -> AccountSnapshot:
    """An account that only the proxy has, for the views to draw its bars."""
    entry = _entry(account)
    return AccountSnapshot(
        number="-", email=label, org_name="", org_uuid=account.workspace, is_active=False,
        kind="oauth", switchable=False, proxy_active=active,
        usage=replace(entry, last_good=_measurement(entry.last_good)))


def _proxy_label(account: proxy.ProxyAccount, others: list[proxy.ProxyAccount]) -> str:
    """Distinguish unnumbered workspaces even when the first eight characters coincide."""
    same = [a.workspace for a in others if a.id != account.id and a.label.casefold() == account.label.casefold()]
    if not same:
        return account.label
    workspace = account.workspace
    size = 8
    while size < len(workspace) and any(other.startswith(workspace[:size]) for other in same):
        size += 1
    return f"{account.label} [{workspace[:size] or 'unknown'}]"


def _snapshot(status: bool, reuse_s: float, internal: bool) -> dict:
    store = Store()
    result = {"schemaVersion": 1, "activeAccountNumber": None, "accounts": []}
    if not store.index.exists():
        return result
    cache = UsageStore(store.root, time.time)
    pending = []
    try:
        with store.locked():
            try:
                check_storage(store.home)
                live = Login.read(store.home)
            except (ClaudeSwitchError, OSError):
                live = None
                result["error"] = "Cannot read live file-backed Codex login."
            if internal:
                result["total"] = len(store.accounts)
            identities = {str(a.number): (a.email, a.uid) for a in store.accounts}
            entries = cache.entries(identities)
            for account in store.accounts:
                active = live is not None and live.uid == account.uid
                if active:
                    result["activeAccountNumber"] = str(account.number)
                if status and not active:
                    continue
                row = account_info(account)
                row["uid"], row["priority"] = account.uid, account.priority
                row["running"] = store.is_running(account.uid)
                row["active"] = active
                result["accounts"].append(row)
                entry = entries[row["number"]]
                _show(row, "unavailable", entry)
                try:
                    login = live if active else Login.read(store.profile(account.uid))
                except (OSError, ClaudeSwitchError):
                    login = None
                if not login or login.uid != account.uid or store.is_dead(login):
                    _show(row, "sign in again", entry)
                elif not store.is_unsaved(login) and (state := _settled(entry, login, reuse_s)):
                    _show(row, state, entry, _expired_note(store, login) if state == "login expired" else None)
                else:
                    pending.append((row, login))
            if live and result["activeAccountNumber"] is None:
                result["error"] = "Live Codex login not managed. Run 'cswap codex add'."
    except (ClaudeSwitchError, OSError):
        result["error"] = "Cannot read Codex accounts. Check the store and retry."
        return result
    if result["activeAccountNumber"] and daemon.may_be_stale():
        result["warning"] = daemon.NOTE
    if pending:
        try:
            _ask(pending, cache, identities)
        except (ClaudeSwitchError, OSError):
            result["error"] = "Cannot save Codex usage. Check the store and retry."
    return result


def _finish(result: dict, internal: bool, status: bool) -> dict:
    if not internal:
        for row in result["accounts"]:
            if not status and (usable_at := availability(row).resets_at):
                row["usableAt"] = usable_at
            del row["uid"], row["priority"], row["running"]
            row |= _json_fields(row["usage"]["state"], row.pop("entry"))
    return result


def _proxy_state(account: proxy.ProxyAccount) -> str:
    """What the proxy says about one of its logins. Nothing for one that works."""
    what = {"limited": "at its limit", "paused": "paused after an error"}.get(account.status)
    if what:
        try:
            countdown, clock = oauth.format_reset(account.retry_at)
            return f"{what} until {clock}, in {countdown}"
        except (OSError, OverflowError, TypeError, ValueError):
            return what
    return {"ok": "", "signed-out": "signed out on the proxy"}.get(account.status, account.status)


def _own(store: Store, accounts: Iterable[proxy.ProxyAccount]) -> list[dict | None]:
    """cswap's account for each of the proxy's, or None for one that only it has."""
    with store.locked():
        mine = [account_info(account) for account in store.accounts]
    return [next((row for row in mine if a.is_same(row["email"], row["workspace"])), None) for a in accounts]


def proxy_name(store: Store, account: proxy.ProxyAccount) -> str:
    try:
        own, = _own(store, [account])
    except (ClaudeSwitchError, OSError):
        # The proxy already switched. A local lock cannot undo that.
        return account.label
    return f"Codex Account-{own['number']} ({own['label']})" if own else account.label


_LEFT = {"limited": "was at its limit", "signed-out": "was signed out", "disabled": "was disabled"}


def _last_move(there: proxy.Accounts, names: dict[str, str]) -> str:
    """How the proxy came to the account it uses, if it moved there by itself.
    ``names`` has its accounts by ID."""
    move = there.last_move
    if not there.auto or not move or move.target != there.selected:
        return ""
    text = f"It moved from {names.get(move.source, 'a login that was removed')}"
    if move.reason in _LEFT:
        text += f", which {_LEFT[move.reason]},"
    text += f" to {names[move.target]}"
    try:
        return f"{text} at {oauth.format_reset(move.at)[1]}"
    except (OSError, OverflowError, TypeError, ValueError):
        return text


_CHOOSE = "It does nothing until you choose an account: cswap codex proxy <account>"


def proxy_auto(there: proxy.Accounts, names: dict[str, str]) -> str:
    """What to say below whether the proxy's own switching is on."""
    return _CHOOSE if there.auto and not there.selected else _last_move(there, names)


def proxy_auto_line(auto: bool, note: str) -> str:
    return f"Automatic switching on the proxy is {'on' if auto else 'off'}" + (f". {note}" if note else "")


def proxy_auto_help(there: proxy.Accounts) -> str:
    """What the setting just made means."""
    if not there.auto:
        return "It stays on the account it uses, even at a limit."
    text = ("It changes account when the one it uses is at its limit, signed out or disabled, for everyone "
            "who uses the proxy, until you turn it off.")
    if not there.selected:
        text += f" {_CHOOSE}"
    return text


def moves_on_note(there: proxy.Accounts) -> str:
    """A warning after a choice that the proxy's own switching will undo."""
    if not there.moves_on:
        return ""
    return (f"That account is {_proxy_state(there.current) or there.current.status}. Automatic switching is on, "
            "so the proxy moves on with its next request if another account is usable.")


def proxy_text(store: Store, there: proxy.Accounts) -> str:
    """The proxy's accounts, under the numbers and names they have in cswap."""
    lines = [printer.bolded("Accounts on the proxy:")]
    rows = list(zip(there.accounts, _own(store, there.accounts)))
    others = [account for account, own in rows if not own]
    names = {account.id: own["label"] if own else _proxy_label(account, others) for account, own in rows}
    for account, own in rows:
        name = account.label if own else _proxy_label(account, others)
        if own and own["alias"]:
            name = f"{printer.accent(own['alias'])} ({name})"
        line = f"  {own['number'] if own else '-'}: {name}"
        if account.id == there.selected:
            line += f" {printer.bold_accent('(in use)')}"
        notes = [_plan_label(account.plan) if account.plan else "", _proxy_state(account),
                 "" if own else "only on the proxy"]
        lines.append(line + "".join(printer.muted(f" · {note}") for note in notes if note))
    if not there.accounts:
        lines.append(printer.dimmed("  none"))
    lines.append(printer.dimmed(proxy.TOO_OLD if there.auto is None
                                else proxy_auto_line(there.auto, proxy_auto(there, names))))
    return "\n".join(lines)


def _token_status(store: Store, row: dict) -> str | None:
    """The state of one ChatGPT login, worded as Claude's ``--token-status``."""
    try:
        login = Login.read(store.home if row["active"] else store.profile(row["uid"]))
    except (ClaudeSwitchError, OSError):
        return None
    if not login or login.uid != row["uid"] or not login.access:
        return None
    source = "live login" if row["active"] else "saved login"
    refresh = "yes" if json.loads(login.raw)["tokens"].get("refresh_token") else "no"
    if login.expires is None:
        return f"{source}: unknown expiry, refresh token {refresh}"
    state = "expired" if login.expired else "fresh"
    countdown, clock = oauth.format_reset(datetime.fromtimestamp(login.expires, UTC).isoformat())
    return f"{source}: {state}, refresh token {refresh}, expires {clock} in {countdown}"


def _duration(seconds: int) -> str:
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"


def _window(window: dict) -> dict:
    item = {"pct": window["usedPercent"]}
    if window.get("resetAt") is not None:
        with suppress(OSError, ValueError, OverflowError):
            item["resets_at"] = datetime.fromtimestamp(window["resetAt"], UTC).isoformat()
    return item


def _measurement(reading: dict) -> dict:
    """Adapt the provider's durations, not the primary/secondary positions."""
    measurement = {}
    for window in reading["windows"]:
        seconds = window["seconds"]
        item = _window(window)
        key = {18000: "five_hour", 604800: "seven_day"}.get(seconds)
        if key and key not in measurement:
            measurement[key] = item
        else:
            item["name"] = _duration(seconds)
            measurement.setdefault("other_windows", []).append(item)
    for window in reading.get("scoped", ()):
        seconds = window["seconds"]
        measurement.setdefault("scoped", []).append(
            {**_window(window), "name": f"{window['name']} {_duration(seconds)}", "seconds": seconds})
    return measurement


def _drawn(row: dict) -> UsageEntry:
    """The entry as Claude's views draw one. What needs a new sign-in or a save is
    a note of its own, so old numbers can't hide it. Other failures are shown with them."""
    usage, entry = row["usage"], row["entry"]
    state = usage["state"]
    if state == "API key":
        return UsageEntry(sentinel=USAGE_API_KEY)
    if entry.last_good:
        entry = replace(entry, last_good=_measurement(entry.last_good))
    if signed_out(row):
        return replace(entry, sentinel=_sign_in_again(row))
    if state == "renewed login not saved":
        return replace(entry, sentinel=", ".join(usage.values()))
    if state == "login expired":
        return replace(entry, last_error=", ".join(usage.values()))
    return entry


def card(row: dict) -> AccountSnapshot:
    """Only the presentation model is shared; identifiers stay provider-local."""
    entry = row["entry"]
    workspace = row["workspace"] or ""
    label = row["email"] or ("ChatGPT" if workspace else "API key")
    plan = (entry.last_good or {}).get("plan")
    if plan:
        plan = {"plan": {"planDisplayName": _plan_label(plan)}, "fetchedAt": entry.fetched_at}
    return AccountSnapshot(
        number=row["number"], email=label, alias=row["alias"] or "",
        org_name=workspace[:8], org_uuid=workspace, is_active=row["active"],
        disabled=row["disabled"], kind="oauth" if workspace else "api_key",
        switchable=True, usage=_drawn(row),
        subscription_plan=plan or None, proxy_active=bool(row.get("proxyActive")),
        policy=AccountPolicy(row.get("threshold"), row.get("priority", 0)),
    )


def bar_blocks(view: dict) -> list[tuple[UsageEntry, float | None]]:
    """The accounts' usage as ``fit_usage_layout`` measures it."""
    return [(acc.usage, None) for acc in (*map(card, view["accounts"]), *proxy_cards(view))]


def proxy_cards(view: dict) -> list[AccountSnapshot]:
    """The accounts that only the proxy has and whose limits it knows."""
    return [other["card"] for other in view.get("proxyOnly", ()) if other["card"]]


@printer.codex_accent()
def text(view: dict, *, status: bool = False, usable_first: bool = False,
         token_status: bool = False, beside: Iterable = ()) -> str:
    """The accounts for a person to read. ``beside`` is the usage of the Claude
    accounts printed above them, for bars that line up."""
    from claude_swap.switcher import (
        _usable_in, _usage_entry_lines, _with_own_line, account_heading, fit_usage_layout, status_heading,
    )

    lines = [printer.bold_accent("Codex")]
    if view.get("error"):
        lines.append(printer.dimmed(view["error"]))
    if view.get("warning"):
        lines.append(printer.dimmed(view["warning"]))
    if view.get("proxyNote"):
        lines.append(printer.dimmed(view["proxyNote"]))
    if view.get("proxy", {}).get("auto") and "proxyAuto" in view:
        lines.append(printer.dimmed(proxy_auto_line(True, view["proxyAuto"])))
    cards = [card(row) for row in view["accounts"]]
    if not cards and not view.get("proxyOnly"):
        if not view.get("error"):
            note = "No active managed Codex login." if status else "No managed Codex accounts."
            lines.append(printer.dimmed(note))
        return "\n".join(lines)
    indent = 2 if status else 5
    layout = None
    if printer.stdout_is_terminal():
        settings = load_settings(paths.get_backup_root())
        layout = fit_usage_layout(indent, bar_blocks(view), settings.threshold,
                                  settings.weekly_threshold, beside)
    mode = load_ui_settings(paths.get_backup_root()).org_tag
    emails = [acc.email for acc in cards]
    if not status:
        lines.append(printer.bolded("Accounts:"))
    for index, (row, acc) in enumerate(zip(view["accounts"], cards)):
        if index:
            lines.append("")
        tag = acc.org_name if org_tag_shown(mode, acc.email, emails) else None
        if status:
            identity = f"{acc.alias} · {acc.email}" if acc.alias else acc.email
            if tag:
                identity += f" [{tag}]"
            lines.append(status_heading(acc.number, identity, view.get("total", len(cards))))
        else:
            lines.append(account_heading(
                acc.number, acc.email, alias=acc.alias, active=acc.is_active,
                disabled=acc.disabled, tag=tag, plan=acc.subscription_plan,
                now=time.time(), layout=layout,
                usable_in=_usable_in(availability(row), time.time()) if usable_first else None,
                proxy=acc.proxy_active,
            ))
        own = _with_own_line(layout, acc.policy)
        for line in _usage_entry_lines(acc.usage, account_num=acc.number, layout=own):
            lines.append(" " * indent + line)
        if token_status and (line := _token_status(Store(), row)):
            lines.append(f"{' ' * indent}{printer.dimmed('•')} {printer.muted(line)}")
    for other in view.get("proxyOnly", ()):
        lines += ["", account_heading(
            "-", other["email"], alias="", active=False, disabled=False, tag=None, plan=None,
            now=time.time(), layout=layout, proxy=other["active"],
        ) + printer.dimmed("  · only on the proxy")]
        if other["card"]:
            lines += [" " * indent + line for line in _usage_entry_lines(other["card"].usage, layout=layout)]
    return "\n".join(lines)
