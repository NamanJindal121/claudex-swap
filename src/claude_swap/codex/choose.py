"""Choose the Codex account to switch to, by the rules of Claude's ``switch --strategy``.

Works on the rows of ``views.snapshot(internal=True)`` and changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from claude_swap import oauth

from .store import needs_sign_in, sign_in_again
from .views import ALL_WINDOWS, limits

STRATEGIES = ("best", "next-available")


@dataclass(frozen=True)
class Choice:
    """The row to switch to, or why to stay: ``reason`` is one of Claude's codes."""

    target: dict | None = None
    reason: str = ""
    message: str = ""
    skipped: list[str] = field(default_factory=list)


def headroom(row: dict) -> float | None:
    """Percent left before the first main limit, or None when unknown."""
    return oauth.account_headroom(limits(row), ALL_WINDOWS)


def _dead(row: dict) -> bool:
    return row["usage"]["state"] == "sign in again"


def _unusable(row: dict) -> str | None:
    """The account and why a switch to it would fail or isn't wanted, if so."""
    if row["disabled"]:
        return f"Account-{row['number']} (disabled)"
    if row["running"]:
        return f"Account-{row['number']} (open in `cswap codex run`)"
    if _dead(row):
        return needs_sign_in(row["number"])
    return None


def choose(rows: list[dict], strategy: str) -> Choice:
    """The account ``strategy`` picks. ``best`` moves only to an account that is
    known to have more left than the active one. ``next-available`` takes the
    next account in the rotation that isn't at a limit; unknown usage passes.
    Both name the accounts skipped because they need a new sign-in."""
    start = next((i for i, row in enumerate(rows) if row["active"]), None)
    current = rows[start] if start is not None else None
    others = rows[start + 1:] + rows[:start] if current else rows
    skipped = [why for row in others if (why := _unusable(row))]
    dead = [row["number"] for row in others if _dead(row) and not row["disabled"]]
    others = [row for row in others if not _unusable(row)]
    here = f"staying on Codex Account-{current['number']}." if current else "nothing changed."
    if not others:
        message = f"No other Codex account to switch to, {here}"
        if dead:
            message += " " + sign_in_again(dead)
        return Choice(None, "no-valid-target", message, skipped)
    if strategy == "next-available":
        for row in others:
            left = headroom(row)
            if left is None or left > 0:
                return Choice(row, skipped=skipped)
            skipped.append(f"Account-{row['number']} (at its limit)")
        return Choice(None, "candidates-exhausted", f"All other accounts are at their limits, {here}", skipped)

    skipped = [needs_sign_in(number) for number in dead]
    left = headroom(current) if current else -1.0  # with no login in use, any account is better
    if left is None:
        return Choice(None, "usage-unavailable", f"The usage of the account in use is unknown, {here}", skipped)
    known = [(room, row) for row in others if (room := headroom(row)) is not None]
    if not known:
        return Choice(None, "usage-unavailable", f"No other account's usage is known, {here}", skipped)
    most, target = max(known, key=lambda item: item[0])
    if most > left:
        return Choice(target, skipped=skipped)
    if len(known) < len(others):
        return Choice(None, "usage-unavailable",
                      f"No account is known to have more left, and some usage is unknown, {here}", skipped)
    if left <= 0:
        return Choice(None, "candidates-exhausted", f"All accounts are at their limits, {here}", skipped)
    return Choice(None, "already-best", f"No other account has more left, {here}", skipped)
