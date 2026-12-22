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
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from http.client import HTTPException

from claude_swap import oauth, paths, printer
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.json_output import USAGE_API_KEY, usage_failure_fields, usage_freshness_fields
from claude_swap.models import AccountSnapshot, org_tag_shown
from claude_swap.settings import load_ui_settings
from claude_swap.usage_store import FetchRecord, UsageEntry, UsageStore

from . import daemon
from .auth import Login, check_storage
from .refresh import DeadLogin, Unsaved
from .store import Account, Store

REUSE_S = 60  # how long the dashboard shows a reading before asking again
_REFUSED_WAIT_S = 60  # before asking again with a login the server refused
_FAILURES = {"http-429": "rate limited"}  # any other failed request is "unavailable"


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
    return fetch_usage(renewed) if renewed else reading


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
        return None
    return "ok" if entry.last_good else "unavailable"


def _show(row: dict, state: str, entry: UsageEntry, note: str | None = None) -> None:
    row["entry"] = entry
    row["usage"] = {"state": state}
    if state == "login expired" and row["active"]:  # cswap never renews the login in use
        note = "run codex to renew it"
    if note:
        row["usage"]["note"] = note
    if state == "ok":
        row["usage"] |= _limits(entry.last_good)


def _limits(reading: dict) -> dict:
    return {k: v for k, v in reading.items() if k in ("windows", "scoped")}


def _plan_label(plan: str) -> str:
    return plan.replace("_", " ").title()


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
    if state in ("unavailable", "rate limited"):  # a login state is its own reason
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
        cache.record(outcomes, identities, claims)
    stored = cache.entries(identities)
    for (row, _), reading in zip(pending, readings):
        outcome, entry = outcomes[row["number"]], stored[row["number"]]
        if outcome.error:
            entry = replace(entry, last_error=outcome.error)
        elif not outcome.sentinel:
            entry = UsageEntry(last_good=outcome.usage, fetched_at=now, age_s=0.0)
        _show(row, reading["state"], entry, reading.get("note"))


def account_info(account: Account) -> dict:
    return {"number": str(account.number), "email": account.email or None,
            "alias": account.alias or None, "workspace": account.workspace or None,
            "disabled": account.disabled, "label": account.label}


def snapshot(*, status: bool = False, reuse_s: float = 0, internal: bool = False) -> dict:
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
                row["uid"] = account.uid
                if internal:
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
                    _show(row, state, entry)
                else:
                    pending.append((row, login))
            if live and result["activeAccountNumber"] is None:
                result["error"] = "Live Codex login not managed. Run 'cswap codex add'."
    except (ClaudeSwitchError, OSError):
        result["error"] = "Cannot read Codex accounts. Check the store and retry."
        return _finish(result, internal)
    if result["activeAccountNumber"] and daemon.may_be_stale():
        result["warning"] = daemon.NOTE
    if pending:
        try:
            _ask(pending, cache, identities)
        except (ClaudeSwitchError, OSError):
            result["error"] = "Cannot save Codex usage. Check the store and retry."
    return _finish(result, internal)


def _finish(result: dict, internal: bool) -> dict:
    if not internal:
        for row in result["accounts"]:
            del row["uid"]
            row |= _json_fields(row["usage"]["state"], row.pop("entry"))
    return result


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


def _drawn(usage: dict, entry: UsageEntry) -> UsageEntry:
    """The entry as Claude's views draw one. What needs a new sign-in or a save is
    a note of its own, so old numbers can't hide it. Other failures are shown with them."""
    state = usage["state"]
    if state == "API key":
        return UsageEntry(sentinel=USAGE_API_KEY)
    if entry.last_good:
        entry = replace(entry, last_good=_measurement(entry.last_good))
    if state in ("sign in again", "renewed login not saved"):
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
        switchable=True, usage=_drawn(row["usage"], entry),
        subscription_plan=plan or None,
    )


@printer.codex_accent()
def text(view: dict, *, status: bool = False) -> str:
    from claude_swap.switcher import (
        _usage_entry_lines, account_heading, fit_usage_layout, status_heading,
    )

    lines = [printer.bold_accent("Codex")]
    if view.get("error"):
        lines.append(printer.dimmed(view["error"]))
    if view.get("warning"):
        lines.append(printer.dimmed(view["warning"]))
    cards = [card(row) for row in view["accounts"]]
    if not cards:
        if not view.get("error"):
            note = "No active managed Codex login." if status else "No managed Codex accounts."
            lines.append(printer.dimmed(note))
        return "\n".join(lines)
    indent = 2 if status else 5
    layout = None
    if printer.stdout_is_terminal():
        layout = fit_usage_layout(indent, [(acc.usage, None) for acc in cards])
    mode = load_ui_settings(paths.get_backup_root()).org_tag
    emails = [acc.email for acc in cards]
    if not status:
        lines.append(printer.bolded("Accounts:"))
    for index, acc in enumerate(cards):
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
            ))
        for line in _usage_entry_lines(acc.usage, account_num=acc.number, layout=layout):
            lines.append(" " * indent + line)
    return "\n".join(lines)
