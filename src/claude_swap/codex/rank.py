"""Which Codex account auto-switch moves to: Claude's rules on Codex's numbers.

Works on the rows of ``views.snapshot(internal=True)`` and changes nothing.

It calls private methods and functions of ``autoswitch``, which upstream may rename or
change. ``test_strategies``, ``test_order_of_several_accounts`` and
``test_does_not_bounce_when_every_account_is_over_its_line`` in
``tests/test_codex_auto.py`` fail when that breaks the ranking.
"""

from __future__ import annotations

import math
import time

from claude_swap import oauth
from claude_swap.autoswitch import (
    AutoSwitchEngine, ThresholdMap, _binding_recovery_ts, _seven_day_reset_ts,
)
from claude_swap.lines import BindingWindow, binding_window
from claude_swap.models import AccountPolicy
from claude_swap.settings import AutoSwitchSettings

from .choose import headroom, unusable
from .views import ALL_WINDOWS, limits

# These look for a better account even while the active one is under its line.
EAGER = {"consume-first": "consume-first", "priority-consume-first": "priority"}


class _ClaudeRules(AutoSwitchEngine):
    """The ranking methods of Claude's engine. They judge only the usage handed to
    them, under any account key, and need nothing else of the engine."""

    def __init__(self) -> None:
        self._models = ALL_WINDOWS


_RULES = _ClaudeRules()


def line(row: dict, settings: AutoSwitchSettings) -> float:
    """The account's own switch line, or the shared one."""
    return row.get("threshold") or settings.threshold


def binding(row: dict, settings: AutoSwitchSettings) -> BindingWindow | None:
    """The main limit closest to its switch line, or None when usage is unknown."""
    return binding_window(oauth.relevant_windows(limits(row), ALL_WINDOWS), line(row, settings),
                          settings.weekly_threshold, scale=settings.threshold)


def weekly_reset(row: dict) -> float | None:
    return _seven_day_reset_ts(limits(row), time.time())


def candidates(rows: list[dict]) -> list[dict]:
    """The other accounts a switch could move to, whatever their usage."""
    return [row for row in rows if not row["active"] and not unusable(row) and row["workspace"]]


def departure(row: dict, settings: AutoSwitchSettings) -> dict:
    """What the account looks like when a switch leaves it. ``rank`` compares with it
    later, so that using up the new account never looks like the old one recovering."""
    recovery = _binding_recovery_ts(
        limits(row), ALL_WINDOWS, time.time(), threshold=line(row, settings),
        weekly_threshold=settings.weekly_threshold, scale=settings.threshold)
    return {"leftHeadroom": headroom(row), "leftRecoveryAt": recovery if math.isfinite(recovery) else None}


def rank(rows: list[dict], settings: AutoSwitchSettings, trigger: str, state: dict) -> list[dict]:
    """The accounts to move to, best first. ``state`` holds the last switch: ``lastSwitchFrom``
    and ``lastSwitchTo`` as account IDs, ``leftTrigger`` and the ``departure``."""
    by_uid = {row["uid"]: row for row in rows}
    current = next(row["uid"] for row in rows if row["active"])
    # The target's login must have just worked.
    others = [row["uid"] for row in candidates(rows) if row["usage"]["state"] == "ok"]
    usage = {uid: limits(row) for uid, row in by_uid.items()}
    room = {uid: headroom(row) for uid, row in by_uid.items()}
    thresholds = ThresholdMap(
        {uid: row["threshold"] for uid, row in by_uid.items() if row.get("threshold")}, settings.threshold)
    now = time.time()
    if settings.strategy == "priority-consume-first":
        ordered, _, _ = _RULES._rank_priority_candidates(
            oauth_candidates=others, usage=usage, headroom=room, current=current,
            active_enabled=not by_uid[current]["disabled"], settings=settings, now=now, thresholds=thresholds,
            policies={uid: AccountPolicy(priority=row["priority"]) for uid, row in by_uid.items()})
        return [by_uid[uid] for uid in ordered]

    def ranked(no_return: str | None) -> list[dict]:
        ordered, _, _ = _RULES._rank_candidates(
            trigger=trigger, consume_first=settings.strategy == "consume-first", oauth_candidates=others,
            no_return=no_return, usage=usage, headroom=room, current=current, active_headroom=room[current],
            settings=settings, now=now, thresholds=thresholds)
        return [by_uid[uid] for uid in ordered]

    recovered = _RULES._left_account_recovered(
        state, usage, room, room[current], settings, now, current, thresholds=thresholds)
    no_return = _RULES._no_return_account(
        trigger, state, room, room[current], recovered, settings, current, usage=usage, thresholds=thresholds)
    found = ranked(no_return)
    # Going back is fine if that account has recovered and nothing else is left.
    return found or (ranked(None) if no_return and recovered else [])
