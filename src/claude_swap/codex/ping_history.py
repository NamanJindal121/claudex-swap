"""Bounded, local ping history. Never store prompts, identities or raw child errors."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from ..exceptions import ClaudeSwitchError
from ..fsutil import atomic_write_text, is_link
from . import CodexError
from .models import MODEL_ID

LIMIT = 100
OUTCOMES = {'success', 'failed', 'timeout', 'skipped'}
REASONS = {'window active', 'quota exhausted', 'usage unavailable', 'not dispatched',
           'Codex exited with an error', 'could not run Codex', 'outcome unknown'}
WINDOWS = ('5h', 'weekly')


def _stamp(at):
    return datetime.fromtimestamp(at).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')


def read(store, uid):
    """Read under the account lock. Only known fields are rendered in the terminal."""
    path = store.profile(uid) / 'ping-history.json'
    if is_link(path):
        raise CodexError('Refusing a linked ping history file.')
    try:
        events = json.loads(path.read_bytes())
        if not isinstance(events, list):
            raise ValueError
        for event in events:
            if (event['outcome'] not in OUTCOMES or not MODEL_ID.fullmatch(event['model'])
                    or event['trigger'] not in ('manual', '5h', 'weekly', '5h + weekly')
                    or event.get('reason', '') not in REASONS | {''}):
                raise ValueError
            _stamp(event['at'])
    except FileNotFoundError:
        return []
    except (ValueError, KeyError, TypeError, OverflowError, OSError, RecursionError):
        raise CodexError('Cannot read ping history.') from None
    return events[-LIMIT:]


def record(store, uid, model, windows, outcome, reason=''):
    """Called outside the account lock. History is never an input to scheduling."""
    trigger = ' + '.join(k for k in WINDOWS if k in windows) if windows else 'manual'
    event = dict(at=time.time(), model=model, trigger=trigger, outcome=outcome, reason=reason)
    try:
        with store.locked():
            if not any(a.uid == uid for a in store.accounts):
                return
            events = read(store, uid)
            path = store.profile(uid) / 'ping-history.json'
            atomic_write_text(path, json.dumps((events + [event])[-LIMIT:]), follow_symlinks=False)
    except (ClaudeSwitchError, OSError):
        logging.getLogger(__name__).warning('Could not save Codex ping history.')


def _describe(event):
    detail = f"{event['trigger']} · {event['model']}"
    if event['reason']:
        detail += f" · {event['reason']}"
    return f"{_stamp(event['at'])}  {event['outcome']} · {detail}"


def render(store, *, summary=False, target=None, limit=20):
    from .ping import _state

    lines, recent = [], []
    with store.locked():
        accounts = [store.resolve(target)] if target else store.accounts
        for account in accounts:
            label = f'Account {account.number}'
            if account.alias:
                label += f' ({account.alias})'
            try:
                events = read(store, account.uid)
            except CodexError as exc:
                lines.append(f'{label}: {exc}')
                continue
            if not summary:
                recent.extend((e['at'], f'{label}  {_describe(e)}') for e in reversed(events))
                continue
            lines.append(f"\n{label}" + (' [disabled]' if account.disabled else ''))
            last = next((e for e in reversed(events) if e['outcome'] == 'success'), None)
            lines.append('  Last successful ping: ' + (_describe(last) if last else 'none recorded'))
            if events and events[-1] is not last:
                lines.append('  Latest event: ' + _describe(events[-1]))
            try:
                state = _state(store, account.uid)
                for window in WINDOWS:
                    item = state.get(window, {})
                    if item.get('due'):
                        lines.append(f"  {window} pending check: {_stamp(item['due'])}")
                    elif item.get('reset', 0) > time.time():
                        lines.append(f"  {window} estimated reset: {_stamp(item['reset'])}")
            except (ClaudeSwitchError, OSError, TypeError, ValueError, AttributeError, OverflowError):
                lines.append('  Reset estimates unavailable')
    recent.sort(key=lambda pair: pair[0], reverse=True)
    lines.extend(line for _, line in recent[:limit])
    return '\n'.join(lines) or ('No saved Codex accounts.' if summary else 'No ping events recorded.')
