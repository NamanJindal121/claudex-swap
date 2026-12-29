"""Start an idle Codex window without selecting another account.

A rounded zero is not evidence of inactivity. An idle window reports a full
window ahead on successive reads; a running one keeps a fixed deadline. If
that distinction isn't visible we skip the request. Per-profile state is
updated under Store.locked; usage reads and waiting for Codex happen outside.
"""
from __future__ import annotations

import json
import random
import subprocess
import threading
import time
from contextlib import contextmanager

from .. import paths
from ..autoswitch import ErrorEvent, TickOutcome
from ..fsutil import atomic_write_text, is_link
from ..poll_policy import PING_CONFIRM_S, PING_JITTER_S, MIN_INTERVAL_S
from ..settings import load_codex_settings
from . import CodexError, ping_history
from .auto import NoticeEvent
from .store import Store
from .views import snapshot

WINDOWS = {18000: '5h', 604800: 'weekly'}
MODEL_REQUIRED = 'Choose a Codex model first: cswap config set codex.pingModel MODEL'


def settings():
    return load_codex_settings(paths.get_backup_root())


def _state(store, uid):
    path = store.profile(uid) / 'ping.json'
    if is_link(path):
        raise CodexError("Refusing a linked ping state file.")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_bytes())
    except ValueError:
        raise CodexError("Cannot read Codex ping state.") from None
    if not isinstance(data, dict):
        raise CodexError('Cannot read Codex ping state.')
    return data


def _save(store, uid, state):
    atomic_write_text(store.profile(uid) / 'ping.json', json.dumps(state), follow_symlinks=False)


def _readings(uids):
    view = snapshot(internal=True, ask_proxy=False, ping_uids=uids)
    if view.get('error'):
        raise CodexError(view['error'])
    for row in view['accounts']:
        usage = row['usage']
        if usage['state'] != 'ok' or row['running'] or row['disabled']:
            continue
        windows = {w['seconds']: w for w in usage['windows']}
        if windows.keys() != WINDOWS.keys() or len(usage['windows']) != len(WINDOWS):
            continue
        at = row['entry'].fetched_at
        if at and 0 <= time.time() - at <= 3 and all(w['resetAt'] and w['resetAt'] > at for w in windows.values()):
            yield row['uid'], (at, windows)


def _observe(state, at, windows):
    """Return confirmed idle windows due now, persisting jitter across polls."""
    due = set()
    wake = at + MIN_INTERVAL_S
    blocked = any(w['usedPercent'] >= 100 for w in windows.values())
    for seconds, label in WINDOWS.items():
        w = windows[seconds]
        reset = w['resetAt']
        prev = state.get(label, {})
        if at <= prev.get('at', 0):
            continue
        current = state[label] = {'at': at, 'reset': reset}
        wake = min(wake, reset)
        if at < prev.get('claimedUntil', 0) and not w['usedPercent'] and abs(reset - at - seconds) <= 2:
            current['claimedUntil'] = prev['claimedUntil']
            continue
        if blocked or w['usedPercent'] or abs(reset - at - seconds) > 2:
            continue
        if 'due' not in prev:
            current['due'] = at + random.randint(1, PING_JITTER_S)
        else:
            current['due'] = prev['due']
            elapsed = at - prev['at']
            if elapsed < PING_CONFIRM_S:
                state[label] = prev
                wake = min(wake, prev['at'] + PING_CONFIRM_S)
                continue
            if reset <= prev['reset'] or abs(reset - prev['reset'] - elapsed) > 2:
                current.pop('due')
                continue
            if at >= current['due']:
                due.add(label)
        wake = min(wake, max(current['due'], at + PING_CONFIRM_S))
    state['wake'] = wake
    return due


def _send(store, uid, model, *, observed=None, due=None):
    claimed = False
    triggers = set(due or ())

    def claim():
        nonlocal claimed
        # Called while Store holds the account lock, immediately before spawn.
        cfg = settings()
        state = _state(store, uid)
        now = time.time()
        if cfg.ping_model != model or (observed is not None and (
                not cfg.auto_ping or state != observed or any(now - state[k]['at'] > 3 for k in due))):
            raise CodexError('Ping cancelled: settings or usage changed.')
        # An interrupted request may have reached Codex. Never replay it blindly.
        for seconds, label in WINDOWS.items():
            w = state.setdefault(label, {})
            if observed is None or 'due' in w:
                if observed is not None:
                    triggers.add(label)
                w.pop('due', None)
                w['claimedUntil'] = now + seconds
        state['wake'] = now + MIN_INTERVAL_S
        _save(store, uid, state)

        claimed = True

    try:
        store.ping(uid, model, claim)
    except subprocess.TimeoutExpired:
        ping_history.record(store, uid, model, triggers, 'timeout', 'outcome unknown')
        raise
    except Exception as exc:
        if not claimed:
            ping_history.record(store, uid, model, triggers, 'skipped', 'not dispatched')
        else:
            reason = 'Codex exited with an error' if isinstance(exc, CodexError) else 'could not run Codex'
            ping_history.record(store, uid, model, triggers, 'failed', reason)
        raise
    # A successful CLI exit is not proof that quota accounting has changed.
    ping_history.record(store, uid, model, triggers, 'success')
    try:
        reading = dict(_readings({uid})).get(uid)
    except (OSError, CodexError):
        reading = None
    if not reading:
        return 'Codex request completed; usage unavailable.'
    at, windows = reading
    parts = []
    for seconds, label in WINDOWS.items():
        w = windows[seconds]
        left = w['resetAt'] - at
        status = 'clock unconfirmed' if not w['usedPercent'] and left >= seconds - 2 else f'reset in {int(left)}s'
        parts.append(f"{label}: {100 - w['usedPercent']:g}% left ({status})")
    return 'Codex request completed; ' + ', '.join(parts)


def manual(store, target):
    model = settings().ping_model
    if not model:
        raise CodexError(MODEL_REQUIRED)
    with store.locked():
        uid = store.resolve(target).uid
    return _send(store, uid, model)


class AutoPing:
    def __init__(self, emit, dry_run=False):
        self.emit = emit
        self.dry_run = dry_run
        self.stop = threading.Event()
        self.preview = {}  # dry runs keep observations only in this process
        self.delay = MIN_INTERVAL_S

    def tick(self):
        self.delay = MIN_INTERVAL_S
        try:
            return self._tick()
        except Exception as exc:
            self.emit(ErrorEvent(message=str(exc) if isinstance(exc, CodexError) else f'Ping: {type(exc).__name__}'))
            return TickOutcome.ERROR

    def _tick(self):
        cfg = settings()
        if not cfg.auto_ping:
            return TickOutcome.NO_ACTION
        if not cfg.ping_model:
            raise CodexError(MODEL_REQUIRED)
        store = Store()
        now = time.time()
        with store.locked():
            accounts = {a.uid: a.number for a in store.accounts if not a.disabled}
        outcome = TickOutcome.NO_ACTION
        next_check = now + MIN_INTERVAL_S
        for uid, number in accounts.items():
            if self.stop.is_set():
                break
            try:
                wake, sent = self._check(store, uid, number, cfg.ping_model)
                next_check = min(next_check, wake)
                if sent and outcome != TickOutcome.ERROR:
                    outcome = TickOutcome.SWITCHED  # --once exit 0: action taken
            except Exception as exc:
                reason = str(exc) if isinstance(exc, CodexError) else type(exc).__name__
                self.emit(ErrorEvent(message=f'Account-{number} ping: {reason}'))
                outcome = TickOutcome.ERROR
        self.delay = max(1, next_check - time.time())
        return outcome

    def _check(self, store, uid, number, model):
        with store.locked():
            state = self.preview.get(uid) if self.dry_run else None
            state = state or _state(store, uid)
            wake = state.get('wake', 0)
        if wake > time.time():
            return wake, False
        pending = {key for key in WINDOWS.values() if 'due' in state.get(key, {})}
        reading = dict(_readings({uid})).get(uid)
        if not reading:
            if pending and not self.dry_run:
                # Retire this observation once; a fresh pair of readings must
                # establish idleness again after an outage.
                with store.locked():
                    if _state(store, uid) != state:
                        return time.time() + MIN_INTERVAL_S, False
                    for key in pending:
                        state[key].pop('due', None)
                    _save(store, uid, state)
                ping_history.record(store, uid, model, pending, 'skipped', 'usage unavailable')
            return time.time() + MIN_INTERVAL_S, False
        with store.locked():
            if not any(a.uid == uid and not a.disabled for a in store.accounts):
                return time.time() + MIN_INTERVAL_S, False
            if not self.dry_run and _state(store, uid) != state:
                return time.time() + MIN_INTERVAL_S, False
            due = _observe(state, *reading)
            if self.dry_run:
                self.preview[uid] = state
            else:
                _save(store, uid, state)
        cancelled = {key for key in pending if 'due' not in state[key]}
        if cancelled and not self.dry_run:
            blocked = any(w['usedPercent'] >= 100 for w in reading[1].values())
            ping_history.record(store, uid, model, cancelled, 'skipped',
                                'quota exhausted' if blocked else 'window active')
        if not due or self.stop.is_set():
            return state['wake'], False
        if self.dry_run:
            message = '[dry-run] would ping ' + ', '.join(sorted(due))
            state['wake'] = time.time() + MIN_INTERVAL_S
        else:
            message = _send(store, uid, model, observed=state, due=due)
        self.emit(NoticeEvent(message=f'Account-{number}: {message}'))
        return time.time() + MIN_INTERVAL_S, not self.dry_run

    def run(self):
        while not self.stop.is_set():
            self.tick()
            self.stop.wait(self.delay)

    @contextmanager
    def alongside(self):
        if not settings().auto_ping:
            yield
            return
        thread = threading.Thread(target=self.run)
        thread.start()
        try:
            yield
        finally:
            self.stop.set()
            thread.join()
