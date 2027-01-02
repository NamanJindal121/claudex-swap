"""The ChatGPT account a CLIProxyAPI proxy uses, read and changed through its
``account-switch`` plugin (https://github.com/router-for-me/CLIProxyAPI). The
plugin can also switch by itself. cswap only turns that on or off and shows it.

The proxy has logins of its own. None is copied to or from it: a refresh token
works only once. Its address and key are kept in .cswap/proxy.json, private
like the saved logins beside it. The key goes only to that address, over HTTPS
or to this machine, and never along a redirect.
"""

from __future__ import annotations

import json
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlsplit

from claude_swap.fsutil import atomic_write_text, is_link
from claude_swap.oauth import _NoRedirect

from . import CodexError

_API = "/v0/resource/plugins/account-switch/"
_LOCAL = {"localhost", "127.0.0.1", "::1"}
# A list waits this long for the proxy at most, counted from its start.
WAIT_S = 2.0
_PATIENT_S = 15.0  # for a command that is only about the proxy
# The dashboard redraws every few seconds and shows the last answer this long.
_REUSE_S = 30.0
_CLOCKS_DIFFER_S = 60
NOT_SET_UP = "No proxy is set up. Run: cswap codex proxy --setup <address>"
TOO_OLD = "The proxy's account-switch plugin can't switch by itself. Update it to v0.2.0 or newer."
_NOTES = {
    "unreachable": "The proxy can't be reached, so the account it uses isn't shown.",
    "refused": "The proxy refused its key. Set it up again: cswap codex proxy --setup <address>",
}


class ProxyError(CodexError):
    """A request to the proxy failed. ``state`` is what ``--json`` calls it."""

    def __init__(self, message: str, state: str = "unreachable", *, sent: bool = False) -> None:
        super().__init__(message)
        self.state = state
        self.sent = sent  # the proxy may have acted on it


@dataclass(frozen=True)
class Usage:
    """The limits OpenAI named in its last answer to this account through the proxy."""

    read_at: float
    windows: list[dict]  # as ``views`` keeps them

    @classmethod
    def parse(cls, doc: object) -> Usage | None:
        """None without figures, or if any of them can't be read. Plugins older than
        v0.3.0 have none."""
        try:
            read_at = _epoch(doc["readAt"])
            windows = []
            for window in doc["windows"]:
                used, minutes, reset = window["usedPercent"], window["windowMinutes"], window["resetsAt"]
                if type(used) not in (float, int) or not 0 <= used <= 100 or type(minutes) is not int or minutes <= 0:
                    return None
                windows.append({"usedPercent": used, "seconds": minutes * 60,
                                "resetAt": None if reset is None else int(_epoch(reset))})
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            return None
        # A time still to come would hide every later reading of cswap's own.
        return cls(read_at, windows) if windows and read_at <= time.time() + _CLOCKS_DIFFER_S else None


def _epoch(text: str) -> float:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError
    return at.timestamp()


@dataclass(frozen=True)
class ProxyAccount:
    id: str
    email: str
    workspace: str
    plan: str
    status: str
    retry_at: str
    usage: Usage | None = None

    @property
    def label(self) -> str:
        return self.email or "ChatGPT"

    def is_same(self, email: str | None, workspace: str | None) -> bool:
        """Whether this is cswap's account with that email and ChatGPT account ID.
        Neither alone is enough: a workspace has several members, and a person
        several workspaces."""
        return bool(email and workspace) and (
            (self.email.casefold(), self.workspace) == (email.casefold(), workspace))


@dataclass(frozen=True)
class Move:
    """The proxy's last automatic switch. Its logins may have been removed since."""

    source: str
    target: str
    at: str
    reason: str

    @classmethod
    def parse(cls, row: object) -> Move | None:
        if not isinstance(row, dict):
            return None
        return cls(*(_shown(row.get(name)) for name in ("from", "to", "at", "reason")))


@dataclass(frozen=True)
class Accounts:
    selected: str | None
    accounts: tuple[ProxyAccount, ...]
    auto: bool | None = None  # whether the proxy switches by itself. None: its plugin can't
    last_move: Move | None = None

    @classmethod
    def parse(cls, doc: dict) -> Accounts:
        if doc["schemaVersion"] != 1 or not isinstance(doc["accounts"], list):
            raise ValueError
        accounts = tuple(
            ProxyAccount(row["id"], _shown(row["email"]), _shown(row["accountId"]),
                         _shown(row.get("plan")), _shown(row["status"]), _shown(row.get("retryAt")),
                         Usage.parse(row.get("usage")))
            for row in doc["accounts"])
        ids = {a.id for a in accounts}
        if len(ids) != len(accounts) or not all(_shown(i) for i in ids):
            raise ValueError
        if doc["selected"] is not None and doc["selected"] not in ids:
            raise ValueError
        auto = doc.get("auto")
        return cls(doc["selected"], accounts, auto if isinstance(auto, bool) else None,
                   Move.parse(doc.get("lastAutoSwitch")))

    @property
    def current(self) -> ProxyAccount:
        """The selected login after a confirmed switch."""
        return next(a for a in self.accounts if a.id == self.selected)

    @property
    def moves_on(self) -> bool:
        """Whether the proxy's next request makes it leave the selected login."""
        return bool(self.auto and self.selected) and self.current.status in ("limited", "signed-out", "disabled")

    def find(self, email: str | None, workspace: str | None) -> ProxyAccount | None:
        """The proxy's login for cswap's account. Of two, the one in use."""
        same = [a for a in self.accounts if a.is_same(email, workspace)]
        return next((a for a in same if a.id == self.selected), same[0] if same else None)


def login_for(there: Accounts, account: dict) -> ProxyAccount:
    """The proxy's login for one of cswap's accounts (``views.account_info``)."""
    found = there.find(account["email"], account["workspace"])
    if not found:
        raise CodexError(f"Codex Account-{account['number']} ({account['label']}) isn't on the proxy. "
                         "Sign in to it there first.")
    return found


def _shown(text: object) -> str:
    """``text`` from the proxy, if it is safe to print."""
    return text if isinstance(text, str) and text.isprintable() and len(text) <= 200 else ""


@dataclass(frozen=True)
class Proxy:
    address: str
    key: str = field(repr=False)

    @classmethod
    def at(cls, address: str, key: str) -> Proxy:
        """Check what a person entered. Neither value is repeated in an error."""
        try:
            url = urlsplit(address)
            host, _ = url.hostname, url.port
        except ValueError:
            host = None
        if not host or url.scheme not in ("http", "https") or not re.fullmatch("[!-~]+", address):
            raise CodexError("Enter the proxy's address, starting with https://.")
        if url.scheme == "http" and host not in _LOCAL:
            raise CodexError("Use https://, or http:// only for a proxy on this computer. "
                             "Anything else would send the key unprotected.")
        if any(c in url.netloc for c in "@%\\") or "?" in address or "#" in address:
            raise CodexError("Enter the plain address, without a login, '?' or '#'.")
        if not re.fullmatch("[!-~]+", key):
            raise CodexError("Missing or unusable proxy key.")
        return cls(f"{url.scheme}://{url.netloc}{url.path.rstrip('/')}", key)

    def _get(self, path: str, timeout: float) -> tuple[int, object]:
        request = urllib.request.Request(self.address + _API + path, headers={
            "Accept": "application/json", "User-Agent": "claudex-swap"})
        request.add_unredirected_header("Authorization", f"Bearer {self.key}")
        # A web proxy from the environment would read a plain request, key included.
        direct = urllib.request.ProxyHandler({})
        try:
            with urllib.request.build_opener(_NoRedirect, direct).open(request, timeout=timeout) as reply:
                return reply.status, json.loads(reply.read(512 * 1024))
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    return exc.code, json.loads(exc.read(64 * 1024))
                except (OSError, HTTPException, ValueError, RecursionError):
                    return exc.code, None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLError):
                raise ProxyError("The proxy's HTTPS certificate isn't accepted.") from None
            raise ProxyError("The proxy can't be reached.", sent=isinstance(exc.reason, TimeoutError)) from None
        except (OSError, HTTPException):
            raise ProxyError("The proxy didn't answer.", sent=True) from None
        except (ValueError, RecursionError):
            raise ProxyError("The proxy's answer can't be read.", sent=True) from None

    def _accounts(self, path: str, timeout: float) -> Accounts:
        status, doc = self._get(path, timeout)
        if status == 401:
            raise ProxyError(_NOTES["refused"], "refused")
        if 300 <= status < 400:
            raise ProxyError("The proxy sends requests on to another address. Set up that one instead.")
        if path != "accounts" and (status == 408 or status >= 500):
            raise ProxyError("The proxy did not confirm the change.", sent=True)
        if status != 200:
            said = _shown(doc.get("error")) if isinstance(doc, dict) else ""
            if status == 404 and path.startswith("auto?"):
                raise ProxyError(TOO_OLD)
            if said:
                raise ProxyError(f"The proxy answered: {said.replace(self.key, '…')}")
            if status == 404:
                raise ProxyError("There is no account-switch plugin at this address.")
            raise ProxyError(f"The proxy answered with an error (HTTP {status}).")
        try:
            accounts = Accounts.parse(doc)
            # A misconfigured endpoint might echo its Authorization header.
            shown = [*accounts.accounts, *([accounts.last_move] if accounts.last_move else [])]
            if any(isinstance(value, str) and self.key in value for part in shown for value in vars(part).values()):
                raise ValueError
            return accounts
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ProxyError("The proxy's answer can't be read. Its plugin may need another "
                             "version of cswap.", sent=True) from None

    def accounts(self, timeout: float = _PATIENT_S) -> Accounts:
        return self._accounts("accounts", timeout)

    def use(self, pick: Callable[[Accounts], ProxyAccount]) -> tuple[Accounts, bool]:
        """Switch the proxy to the account ``pick`` finds among its accounts, and
        say whether that changed anything."""
        accounts = self._before_change()
        account = pick(accounts)
        if account.id == accounts.selected:
            _remember(self, Answer("ok", accounts), _moment())
            return accounts, False
        accounts = self._change(f"select?account={quote(account.id, safe='')}",
                                "the switch. See what it uses now")
        if accounts.selected != account.id or not any(
            a.id == account.id and (a.email, a.workspace) == (account.email, account.workspace)
            for a in accounts.accounts
        ):
            raise ProxyError("The proxy didn't switch.")
        return accounts, True

    def set_auto(self, on: bool) -> tuple[Accounts, bool]:
        """Turn the proxy's own switching on or off, and say whether that changed
        anything. The proxy saves it, for everyone who uses it."""
        accounts = self._before_change()
        if accounts.auto is None:
            raise ProxyError(TOO_OLD)
        if accounts.auto == on:
            _remember(self, Answer("ok", accounts), _moment())
            return accounts, False
        accounts = self._change(f"auto?enabled={'true' if on else 'false'}",
                                "the change. See whether it was made")
        if accounts.auto != on:
            raise ProxyError("The proxy didn't change its automatic switching.")
        return accounts, True

    def _before_change(self) -> Accounts:
        try:
            return self.accounts()
        except ProxyError as exc:
            raise ProxyError(str(exc), exc.state) from None  # nothing was sent that changes anything

    def _change(self, path: str, what: str) -> Accounts:
        try:
            accounts = self._accounts(path, _PATIENT_S)
        except ProxyError as exc:
            if exc.sent:
                _remember(self, UNCERTAIN, _moment())
                raise ProxyError(f"The proxy didn't confirm {what}: cswap codex proxy", sent=True) from None
            raise
        _remember(self, Answer("ok", accounts), _moment())
        return accounts


def _file(root: Path) -> Path:
    if is_link(root):
        raise CodexError("Refusing a linked Codex profile directory.")
    return root / "proxy.json"


def load(root: Path) -> Proxy | None:
    """The proxy that was set up, or None."""
    try:
        path = _file(root)
        if is_link(path):
            raise CodexError("Refusing a linked proxy configuration.")
        doc = json.loads(path.read_bytes())
        return Proxy.at(doc["address"], doc["key"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, CodexError):
        raise CodexError("Cannot read the saved proxy. Set it up again: "
                         "cswap codex proxy --setup <address>") from None


def save(root: Path, proxy: Proxy) -> None:
    atomic_write_text(_file(root), json.dumps({"address": proxy.address, "key": proxy.key}),
                      follow_symlinks=False)


def forget(root: Path) -> bool:
    """Forget the address and the key. False if there were none."""
    try:
        _file(root).unlink()
        _forget()
    except FileNotFoundError:
        return False
    return True


@dataclass(frozen=True)
class Answer:
    state: str  # ok, unreachable or refused
    accounts: Accounts = Accounts(None, ())
    note: str = ""


# A selection may have committed. Supersede older reads but never reuse this
# result for a new list: only the plugin can confirm what happened.
UNCERTAIN = Answer("unreachable", note="Proxy selection not confirmed. Checking again…")

# What the proxy last answered: which proxy, when it was asked, and the answer.
_last: tuple[Proxy, float, Answer] | None = None
_last_lock = threading.Lock()
_latest = 0.0


def _moment() -> float:
    """The time, always later than at the call before, to tell what was asked first.
    Windows' own clock can stand still for 16 ms."""
    global _latest
    with _last_lock:
        _latest = max(time.monotonic(), math.nextafter(_latest, math.inf))
        return _latest


def _remember(proxy: Proxy, answer: Answer, asked: float) -> Answer:
    """Keep ``answer``, unless a later question has one: a list that was asked for
    before a switch must not bring the old account back."""
    global _last
    with _last_lock:
        if _last and _last[0] == proxy and _last[1] > asked:
            return _last[2]
        _last = proxy, asked, answer
        return answer


def _forget() -> None:
    global _last
    with _last_lock:
        _last = None


class Question:
    """Asks the proxy beside other work, so that a slow or absent one holds up
    nothing for longer than ``WAIT_S``."""

    def __init__(self, proxy: Proxy, *, reuse: bool) -> None:
        self._proxy, self._asked = proxy, _moment()
        last = _last
        self._answer = None
        if (reuse and last and last[0] == proxy and last[2] is not UNCERTAIN
                and self._asked - last[1] < _REUSE_S):
            self._answer = last[2]
            return
        # A daemon thread: one that still waits for the network doesn't keep cswap from ending.
        self._thread = threading.Thread(target=self._ask, daemon=True)
        self._thread.start()

    def _ask(self) -> None:
        try:
            answer = Answer("ok", self._proxy.accounts(WAIT_S))
        except ProxyError as exc:
            answer = Answer(exc.state, note=_NOTES[exc.state])
        self._answer = _remember(self._proxy, answer, self._asked)

    def answer(self) -> Answer:
        if self._answer is None:
            self._thread.join(max(0.0, self._asked + WAIT_S - time.monotonic()))
        # The usage checks may have outlasted a concurrent selection.
        last = _last
        if last and last[0] == self._proxy and last[1] > self._asked:
            return last[2]
        return self._answer or _remember(
            self._proxy, Answer("unreachable", note=_NOTES["unreachable"]), self._asked)


def ask(root: Path, *, reuse: bool) -> Callable[[], Answer] | None:
    """Ask the proxy for its accounts now and return what waits for the answer,
    or None without a proxy."""
    try:
        proxy = load(root)
    except CodexError as exc:
        unreadable = Answer("unreachable", note=str(exc))
        return lambda: unreadable
    return Question(proxy, reuse=reuse).answer if proxy else None
