"""Codex snapshots for the terminal and Textual.

Codex's ChatGPT backend uses /wham/usage. Send only a workspace's access
bearer to that fixed HTTPS origin, never a refresh token or API key. This is
an internal endpoint; an unknown response is not a zero-usage reading.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.client import HTTPException

from claude_swap import paths, printer
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.json_output import USAGE_API_KEY
from claude_swap.models import AccountSnapshot, org_tag_shown
from claude_swap.settings import load_ui_settings
from claude_swap.usage_store import UsageEntry

from . import daemon
from .auth import Login, check_storage
from .refresh import DeadLogin, Unsaved
from .store import Account, Store


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_usage(login: Login) -> dict:
    if not login.access:
        return {"state": "API key"}
    if login.expired:
        return {"state": "login expired"}
    try:
        request = urllib.request.Request(
            "https://chatgpt.com/backend-api/wham/usage",
            headers={"Authorization": f"Bearer {login.access}",
                     "ChatGPT-Account-Id": login.workspace, "Accept": "application/json"},
        )
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=4) as response:
            payload = json.loads(response.read(512 * 1024))
            limits = payload["rate_limit"]
        windows = []
        for name in ("primary_window", "secondary_window"):
            window = limits.get(name)
            if not window:
                continue
            used = window["used_percent"]
            seconds = window["limit_window_seconds"]
            reset = window.get("reset_at")
            if type(used) not in (float, int) or not 0 <= used <= 100:
                continue
            if type(seconds) is not int or seconds <= 0:
                continue
            windows.append({"usedPercent": used, "seconds": seconds,
                            "resetAt": reset if type(reset) is int else None})
        if windows:
            reading = {"state": "ok", "windows": windows}
            plan = payload.get("plan_type")
            if isinstance(plan, str) and plan.isprintable() and len(plan) <= 40:
                reading["plan"] = plan.replace("_", " ").title()
            return reading
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 401:
            return {"state": "login expired"}
        if exc.code == 429:
            return {"state": "rate limited"}
    except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return {"state": "unavailable"}


def _usage(login: Login) -> dict:
    reading = fetch_usage(login)
    if reading["state"] != "login expired":
        return reading
    try:
        renewed = Store().renew(login)
    except DeadLogin:
        return {"state": "sign in again"}
    except Unsaved as exc:
        return {"state": "renewed login not saved", "note": exc.note}
    except (ClaudeSwitchError, OSError):
        renewed = None  # in use or locked; its owner renews it
    return fetch_usage(renewed) if renewed else reading


def _noted(reading: dict, active: bool) -> dict:
    """cswap never renews the login in use, so say who does."""
    if active and reading["state"] == "login expired":
        return {**reading, "note": "run codex to renew it"}
    return reading


def account_info(account: Account) -> dict:
    return {"number": str(account.number), "email": account.email or None,
            "alias": account.alias or None, "workspace": account.workspace or None,
            "disabled": account.disabled, "label": account.label}


def snapshot(*, status: bool = False, cache: dict | None = None, full: bool = False, internal: bool = False) -> dict:
    store = Store()
    result = {"schemaVersion": 1, "activeAccountNumber": None, "accounts": []}
    if not store.index.exists():
        return result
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
            for account in store.accounts:
                active = live is not None and live.uid == account.uid
                if active:
                    result["activeAccountNumber"] = str(account.number)
                if status and not active:
                    continue
                row = account_info(account)
                if internal:
                    row["uid"] = account.uid
                row["active"] = active
                row["usage"] = {"state": "unavailable"}
                result["accounts"].append(row)
                try:
                    login = live if active else Login.read(store.profile(account.uid))
                except (OSError, ClaudeSwitchError):
                    login = None
                if not login or login.uid != account.uid:
                    row["usage"] = {"state": "sign in again"}
                    continue
                cached = cache.get(login.uid) if cache is not None else None
                if not full and cached and time.monotonic() - cached[0] < 60:
                    row["usage"] = cached[1]
                    if internal:
                        row["fetchedAt"] = cached[2]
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
        with ThreadPoolExecutor(max_workers=4) as workers:
            readings = workers.map(_usage, (login for _, login in pending))
            for (row, login), reading in zip(pending, readings):
                row["usage"] = usage = _noted(reading, row["active"])
                fetched_at = time.time()
                if internal:
                    row["fetchedAt"] = fetched_at
                if cache is not None:
                    cache[login.uid] = (time.monotonic(), usage, fetched_at)
    # Plan labels are presentation metadata, not part of the usage JSON contract.
    for row in result["accounts"]:
        if "plan" in row["usage"]:
            row["usage"] = row["usage"].copy()
            plan = row["usage"].pop("plan")
            if internal:
                row["plan"] = plan
    return result


def _duration(seconds: int) -> str:
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"


def _entry(reading: dict, fetched_at: float) -> UsageEntry:
    """Adapt the provider's durations, not the primary/secondary positions."""
    if reading["state"] == "API key":
        return UsageEntry(sentinel=USAGE_API_KEY)
    if reading["state"] != "ok":
        state = ", ".join(reading[key] for key in ("state", "note") if key in reading)
        return UsageEntry(last_error=None if state == "unavailable" else state)
    measurement = {}
    for window in reading["windows"]:
        seconds = window["seconds"]
        item = {"pct": window["usedPercent"]}
        if window.get("resetAt") is not None:
            try:
                item["resets_at"] = datetime.fromtimestamp(window["resetAt"], UTC).isoformat()
            except (OSError, ValueError, OverflowError):
                pass
        key = {18000: "five_hour", 604800: "seven_day"}.get(seconds)
        if key and key not in measurement:
            measurement[key] = item
        else:
            item["name"] = _duration(seconds)
            measurement.setdefault("other_windows", []).append(item)
    return UsageEntry(last_good=measurement, fetched_at=fetched_at,
                      age_s=max(0, time.time() - fetched_at))


def card(row: dict) -> AccountSnapshot:
    """Only the presentation model is shared; identifiers stay provider-local."""
    fetched_at = row.get("fetchedAt", time.time())
    workspace = row["workspace"] or ""
    label = row["email"] or ("ChatGPT" if workspace else "API key")
    plan = None
    if row.get("plan"):
        plan = {"plan": {"planDisplayName": row["plan"]}, "fetchedAt": fetched_at}
    return AccountSnapshot(
        number=row["number"], email=label, alias=row["alias"] or "",
        org_name=workspace[:8], org_uuid=workspace, is_active=row["active"],
        disabled=row["disabled"], kind="oauth" if workspace else "api_key",
        switchable=True, usage=_entry(row["usage"], fetched_at), subscription_plan=plan,
    )


def text(view: dict, *, status: bool = False) -> str:
    from claude_swap.switcher import (
        _usage_entry_lines, account_heading, fit_usage_layout, status_heading,
    )

    lines = [printer.bolded("Codex")]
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
