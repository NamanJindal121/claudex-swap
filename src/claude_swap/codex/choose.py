"""Choose the Codex account to switch to, by the rules of Claude's ``switch --strategy``.

Works on the rows of ``views.snapshot(internal=True)`` and changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from claude_swap import oauth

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


def _unusable(row: dict) -> str | None:
    """Why a switch to this account would fail or isn't wanted."""
    if row["disabled"]:
        return "disabled"
    if row["running"]:
        return "open in `cswap codex run`"
    if row["usage"]["state"] == "sign in again":
        return "sign in again"
    return None


def choose(rows: list[dict], strategy: str) -> Choice:
    """The account ``strategy`` picks. ``best`` moves only to an account that is
    known to have more left than the active one. ``next-available`` takes the
    next account in the rotation that isn't at a limit; unknown usage passes."""
    start = next((i for i, row in enumerate(rows) if row["active"]), None)
    current = rows[start] if start is not None else None
    others = rows[start + 1:] + rows[:start] if current else rows
    skipped = [f"Account-{row['number']} ({why})" for row in others if (why := _unusable(row))]
    others = [row for row in others if not _unusable(row)]
    here = f"staying on Codex Account-{current['number']}." if current else "nothing changed."
    if not others:
        return Choice(None, "no-valid-target", f"No other Codex account to switch to, {here}", skipped)
    if strategy == "next-available":
        for row in others:
            left = headroom(row)
            if left is None or left > 0:
                return Choice(row, skipped=skipped)
            skipped.append(f"Account-{row['number']} (at its limit)")
        return Choice(None, "candidates-exhausted", f"All other accounts are at their limits, {here}", skipped)

    left = headroom(current) if current else -1.0  # with no login in use, any account is better
    if left is None:
        return Choice(None, "usage-unavailable", f"The usage of the account in use is unknown, {here}")
    known = [(room, row) for row in others if (room := headroom(row)) is not None]
    if not known:
        return Choice(None, "usage-unavailable", f"No other account's usage is known, {here}")
    most, target = max(known, key=lambda item: item[0])
    if most > left:
        return Choice(target)
    if len(known) < len(others):
        return Choice(None, "usage-unavailable",
                      f"No account is known to have more left, and some usage is unknown, {here}")
    if left <= 0:
        return Choice(None, "candidates-exhausted", f"All accounts are at their limits, {here}")
    return Choice(None, "already-best", f"No other account has more left, {here}")
