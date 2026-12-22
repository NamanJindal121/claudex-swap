"""Switch Codex accounts when the active one nears a limit, once Codex is idle.

Codex's server keeps the login it started with, so a switch reaches open
sessions only through a restart, which interrupts running replies and stops
background commands. The engine therefore switches only when ``activity``
reports neither, and not at all when it can't tell. It changes this computer's
account only, and never contacts a proxy.

It shares Claude's settings, ranking rules (``rank``) and event types, and never
prints. The last switch and an unfinished restart are kept in ``.cswap/autoswitch.json``.
``.cswap/autoswitch-notice.json`` holds what the dashboard shows.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from claude_swap import oauth
from claude_swap.autoswitch import (
    MAX_SLEEP_S, AllExhaustedEvent, AutoSwitchEvent, ErrorEvent, NoSwitchEvent, PollEvent,
    SleepEvent, SwitchEvent, TickOutcome, pct_label,
)
from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.poll_policy import RESET_SLACK_S
from claude_swap.settings import AutoSwitchSettings, atomic_write_json

from . import CodexError, codex_home, daemon
from .activity import Activity, activity
from .choose import headroom
from .rank import EAGER, binding, candidates, departure, line, rank, weekly_reset
from .store import Store, _lock
from .views import ALL_WINDOWS, REUSE_S, availability, limits, snapshot

# While the active account is under its line, readings this old are enough to see
# whether another one is worth a closer look.
_ROUGH_REUSE_S = 600
_ASK_AGAIN_S = 15  # how often a waiting switch checks whether Codex is idle
_NOTICE_S = 600  # a notice outlives an engine that was killed by this much at most
_RESTART_TRIES = 2


@dataclass(frozen=True)
class WaitingEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "waiting"
    to_ref: dict
    waiting_for: tuple[str, ...]
    message: str
    dry_run: bool = False

    def _fields(self) -> dict:
        return {"to": self.to_ref, "waitingFor": list(self.waiting_for), "dryRun": self.dry_run}

    def human(self) -> str:
        if self.dry_run:
            return f"[dry-run] would wait to switch to {self.message}"
        return (f"{self.message}. To switch now, run `cswap codex switch {self.to_ref['number']} "
                "--restart-daemon`. It stops background commands, and replies that take over a minute")


@dataclass(frozen=True)
class NoticeEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "notice"
    message: str

    def _fields(self) -> dict:
        return {"message": self.message}

    def human(self) -> str:
        return self.message


def _ref(row: dict) -> dict:
    return {"number": int(row["number"]), "email": row["email"] or row["label"], "label": row["label"]}


def _notice_path() -> Path:
    return codex_home() / ".cswap" / "autoswitch-notice.json"


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def notice() -> dict | None:
    """What the dashboard shows: a ``text`` and, while a switch waits, the account
    it goes ``to`` and the commands it ``stops``."""
    data = _read(_notice_path())
    return data if data.get("until", 0) > time.time() else None


def switch_now(target: dict) -> None:
    """Make the switch that waits, whatever it interrupts."""
    Store().switch(target["number"], expected=target["uid"])
    daemon.restart(target["uid"])
    _notice_path().unlink(missing_ok=True)


class CodexAutoSwitch:
    def __init__(self, settings: AutoSwitchSettings, on_event: Callable[[AutoSwitchEvent], None],
                 *, dry_run: bool = False) -> None:
        self.settings = settings
        self.dry_run = dry_run
        self._emit = on_event
        self._stop = threading.Event()
        self._woken = threading.Event()  # ends a pause: to stop, or to check again now
        self._waiting = False
        self._reset_ts: float | None = None

    def tick(self) -> TickOutcome:
        """Check once and maybe switch. Never raises."""
        self._waiting, self._reset_ts = False, None
        try:
            return self._tick()
        except LockError:
            self._emit(NoSwitchEvent(reason="busy", detail="another command is using the Codex accounts"))
            return TickOutcome.NO_ACTION
        except ClaudeSwitchError as exc:
            self._emit(ErrorEvent(message=str(exc)))
        except Exception as exc:
            self._emit(ErrorEvent(message=f"{type(exc).__name__}: {exc}"))
        return TickOutcome.ERROR

    def run(self) -> None:
        """Tick until ``stop``."""
        try:
            while not self._stop.is_set():
                self.tick()
                self._pause()
        finally:
            self._no_longer_waiting()

    def stop(self) -> None:
        self._stop.set()
        self._woken.set()

    def wake(self) -> None:
        """Check again now."""
        self._woken.set()

    def apply_threshold(self, threshold: float) -> None:
        self.settings = replace(self.settings, threshold=threshold)

    def _tick(self) -> TickOutcome:
        store = Store()
        view = snapshot(status=True, internal=True, reuse_s=REUSE_S, ask_proxy=False)
        if view.get("error"):
            raise CodexError(view["error"])
        if not view["accounts"]:
            self._emit(NoSwitchEvent(reason="no-active-account", detail="sign in, then run 'cswap codex add'"))
            return TickOutcome.NO_ACTION
        active = view["accounts"][0]
        if not self.dry_run and (outcome := self._finish_restart(store, active)):
            return outcome

        settings, state = self.settings, _read(self._state_path(store))
        window = binding(active, settings)
        self._emit_poll(active)
        eager = EAGER.get(settings.strategy)
        if not window or not window.over and not eager:
            self._no_longer_waiting()
            if window:
                self._below(active)
            elif active["usage"]["state"] == "API key":
                self._emit(NoSwitchEvent(reason="active-api-key",
                                         detail="API-key accounts have no quota to watch"))
            else:
                usage = active["usage"]
                why = ", ".join(filter(None, (usage["state"], usage.get("note"))))
                # Not a sign that it is out of quota, and moving costs a restart.
                self._emit(NoSwitchEvent(reason="active-usage-unknown",
                                         detail=f"{why}; staying until its usage can be read"))
            return TickOutcome.NO_ACTION
        trigger = eager if not window.over else "at-limit" if headroom(active) <= 0 else "proactive"
        if trigger != "at-limit" and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        found = []
        for reuse_s in (_ROUGH_REUSE_S, REUSE_S) if trigger == eager else (REUSE_S,):
            rows = snapshot(internal=True, reuse_s=reuse_s, ask_proxy=False)["accounts"]
            now_active = next((row for row in rows if row["active"]), None)
            if not now_active or now_active["uid"] != active["uid"]:
                self._emit(NoSwitchEvent(reason="account-changed"))
                return TickOutcome.NO_ACTION
            if not binding(now_active, settings):
                self._emit(NoSwitchEvent(reason="active-usage-unknown"))
                return TickOutcome.NO_ACTION
            active, found = now_active, rank(rows, settings, trigger, state)
            if not found:
                self._no_longer_waiting()
                return self._nowhere_to_go(rows, active, trigger)
        return self._switch(store, active, found[0], trigger)

    def _below(self, active: dict) -> TickOutcome:
        window = binding(active, self.settings)
        self._emit(NoSwitchEvent(
            reason="below-threshold",
            detail=f"{window.label} {pct_label(window.pct)}% < {pct_label(window.line)}%"))
        return TickOutcome.NO_ACTION

    def _nowhere_to_go(self, rows: list[dict], active: dict, trigger: str) -> TickOutcome:
        """Say why no account qualifies, with the reasons of Claude's engine."""
        def stay(reason: str, detail: str, outcome: TickOutcome) -> TickOutcome:
            self._emit(NoSwitchEvent(reason=reason, detail=detail))
            return outcome

        others = candidates(rows)
        if not others:
            if trigger in EAGER.values():
                return self._below(active)
            return stay("no-candidates", "no other account to switch to", TickOutcome.BLOCKED)
        if self.settings.strategy == "priority-consume-first":
            if trigger == "priority":
                return stay("already-consuming-priority", "no usable account has higher priority or an earlier "
                            "weekly reset in this tier", TickOutcome.NO_ACTION)
            return stay("no-qualifying-candidate", "no other account is below every switch line with readable "
                        "usage; waiting for recovery", TickOutcome.BLOCKED)
        left = [headroom(row) for row in others]
        if all(room is None for room in left):
            return stay("no-comparison", "no other account has readable usage", TickOutcome.BLOCKED)
        if trigger == "consume-first":
            if weekly_reset(active) is None:
                return stay("reset-unknown", "the active account's weekly reset time is unknown; "
                            "consume-first is idle until it is reported", TickOutcome.NO_ACTION)
            return stay("already-consuming-soonest", "no sooner-resetting account with room to spare",
                        TickOutcome.NO_ACTION)
        if any(room is None or room > 0 for room in left):
            return stay("no-qualifying-candidate", "no other account is enough better than the active one, "
                        "or usage is unreadable", TickOutcome.BLOCKED)
        resets = [(a.resets_ts, a.resets_at) for a in map(availability, [active, *others]) if a.resets_ts]
        self._reset_ts, resets_at = min(resets, default=(None, None))
        self._emit(AllExhaustedEvent(earliest_reset_at=resets_at))
        return TickOutcome.BLOCKED

    def _switch(self, store: Store, active: dict, target: dict, trigger: str) -> TickOutcome:
        event = SwitchEvent(trigger=trigger, from_ref=_ref(active), to_ref=_ref(target), dry_run=self.dry_run)
        work = activity()
        if work and work.running:
            if self.dry_run:
                self._emit(WaitingEvent(to_ref=_ref(target), waiting_for=work.running, dry_run=True,
                                        message=f"{target['label']}: {work.summary}"))
                return TickOutcome.BLOCKED
            return self._wait(target, work, f"Waiting to switch to {target['label']}")
        if self.dry_run:
            self._emit(event)
            return TickOutcome.SWITCHED
        path = self._state_path(store)
        with _lock(store.root / ".autoswitch.lock"):
            before = _read(path)
            if trigger != "at-limit" and self._in_cooldown(before):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION
            if self._stop.is_set():  # while Codex answered
                return TickOutcome.NO_ACTION
            # Saved before the switch, so that the next run can finish a restart this one couldn't.
            atomic_write_json(path, {
                "schemaVersion": 1, "lastSwitchAt": time.time(), "lastSwitchFrom": active["uid"],
                "lastSwitchTo": target["uid"], "leftTrigger": trigger, **departure(active, self.settings),
                "restart": {"uid": target["uid"], "tries": 0}})
            try:
                store.switch(target["number"], expected=target["uid"])
            except BaseException:
                atomic_write_json(path, before)
                raise
            if not store.switched:
                atomic_write_json(path, before)
                self._emit(NoSwitchEvent(reason="already-active"))
                return TickOutcome.NO_ACTION
            self._no_longer_waiting()
            self._emit(event)
            self._restart(path, target)
        return TickOutcome.SWITCHED

    def _finish_restart(self, store: Store, active: dict) -> TickOutcome | None:
        """Carry on with a restart that couldn't happen right after its switch."""
        path = self._state_path(store)
        restart = _read(path).get("restart")
        if not restart:
            return None
        with _lock(store.root / ".autoswitch.lock"):
            if restart["uid"] == active["uid"]:
                return self._restart(path, active)
            self._save_restart(path, None)
        return None

    def _restart(self, path: Path, target: dict) -> TickOutcome | None:
        """Restart Codex's server if it is still idle. The caller holds the lock.
        Returns an outcome while the restart stays due."""
        tries = _read(path)["restart"]["tries"]
        work = activity()
        if work and work.running:
            return self._wait(target, work, f"Switched to {target['label']}, but open Codex sessions "
                                            "still use the previous account")
        # Not if the server is newer than the login. A failed try can have left no server.
        # On Windows may_be_stale can't tell.
        if tries or work and (os.name == "nt" or daemon.may_be_stale()):
            try:
                daemon.restart(target["uid"])
            except CodexError as exc:
                again = tries + 1 < _RESTART_TRIES
                self._save_restart(path, {"uid": target["uid"], "tries": tries + 1} if again else None)
                self._note(str(exc))
                raise
        self._save_restart(path, None)
        self._no_longer_waiting()
        if work and work.failed:
            message = (f"Switched to {target['label']}. The last reply in {', '.join(work.failed)} had failed "
                       "and doesn't resume by itself. Send your message again")
            self._note(message + ".")
            self._emit(NoticeEvent(message=message))
        return None

    def _wait(self, target: dict, work: Activity, message: str) -> TickOutcome:
        self._waiting = True
        message = f"{message}: {work.summary}"
        self._note(message + ".", to=target["uid"], stops=work.commands)
        self._emit(WaitingEvent(to_ref=_ref(target), waiting_for=work.running, message=message))
        return TickOutcome.BLOCKED

    def _emit_poll(self, active: dict) -> None:
        number, settings = active["number"], self.settings
        windows = {label: pct for label, pct, _ in oauth.relevant_windows(limits(active), ALL_WINDOWS)}
        self._emit(PollEvent(
            active=_ref(active), headroom={number: headroom(active)}, threshold=line(active, settings),
            weekly_threshold=settings.weekly_threshold, windows={number: windows} if windows else {},
            fetch_errors={} if windows else {number: active["usage"]["state"]},
        ))

    # -- saved state ----------------------------------------------------------

    @staticmethod
    def _state_path(store: Store) -> Path:
        return store.root / "autoswitch.json"

    @staticmethod
    def _save_restart(path: Path, restart: dict | None) -> None:
        state = _read(path)
        state.pop("restart", None)
        atomic_write_json(path, state | ({"restart": restart} if restart else {}))

    def _in_cooldown(self, state: dict) -> bool:
        return time.time() - state.get("lastSwitchAt", 0) < self.settings.cooldown_seconds

    def _note(self, text: str, **waiting) -> None:
        if not self.dry_run:
            lasts = max(_NOTICE_S, 2 * self.settings.interval_seconds)
            atomic_write_json(_notice_path(), {"text": text, "until": time.time() + lasts, **waiting})

    def _no_longer_waiting(self) -> None:
        if not self.dry_run and "to" in _read(_notice_path()):
            _notice_path().unlink(missing_ok=True)

    # -- loop -----------------------------------------------------------------

    def _pause(self) -> None:
        """Sleep until the next tick, or until Codex is idle if a switch waits for that."""
        interval = self.settings.interval_seconds
        delay = interval * random.uniform(0.9, 1.1)
        if self._reset_ts:
            delay = min(max(self._reset_ts + RESET_SLACK_S - time.time(), interval), MAX_SLEEP_S)
        if delay > interval * 1.5:
            until = datetime.fromtimestamp(time.time() + delay, UTC).isoformat(timespec="seconds")
            self._emit(SleepEvent(seconds=delay, until=until.replace("+00:00", "Z")))
        end = time.monotonic() + delay
        while self._waiting and (left := end - time.monotonic()) > 0:
            if self._woken.wait(min(left, _ASK_AGAIN_S)):
                break
            try:
                work = activity()
            except CodexError:
                continue
            if not work or not work.running:
                return
        self._woken.wait(max(0, end - time.monotonic()))
        if not self._stop.is_set():
            self._woken.clear()
