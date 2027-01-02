"""Codex slots live in CODEX_HOME/.cswap, outside Claude's purge boundary.

There is no cached active pointer. Read the live identity every time. Under
cswap's index lock and Codex's write locks, stage the outgoing login, then
rename the target auth.json directly over the live one. That rename commits
both ownership changes. The journal contains only IDs, not another token.

Codex takes no lock while it renews a login, so a switch can land in the middle.
Codex then stores the new tokens where it finds the old ones: in the live login,
or in ``other_sessions`` beside it. So if Codex may be renewing the outgoing
login, the switch leaves a copy there for a moment and then takes it out again.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from claude_swap.exceptions import ClaudeSwitchError, LockError
from claude_swap.fsutil import atomic_write_bytes, atomic_write_text, is_link, replace_with_retry
from claude_swap.locking import FileLock
from claude_swap.models import normalize_account_priority, normalize_account_threshold
from claude_swap.process_detection import is_pid_alive

from . import CodexError, by_codex, codex_home, refresh, running
from .auth import Login, check_storage, read_config

# How long a switch waits for a renewal that Codex may have started. It usually takes
# about a second. Codex 0.179.0 gives up after 45, too long to hold up a switch.
_RENEWAL_WAIT_S = 5
# Before Codex is asked again to renew the login in use, which can mean starting it.
_ASK_AGAIN_S = 300


@dataclass
class Account:
    number: int
    uid: str
    email: str
    workspace: str
    alias: str = ""
    disabled: bool = False
    threshold: float | None = None  # its own switch line, instead of autoswitch.threshold
    priority: int = 0

    @property
    def label(self) -> str:
        return self.alias or self.email or ("ChatGPT" if self.workspace else "API key")

    @property
    def full_name(self) -> str:
        """Everything that tells it apart from an account with the same email."""
        email = f", {self.email}" if self.alias and self.email else ""
        workspace = f" [{self.workspace[:8]}]" if self.workspace else ""
        return f"Account-{self.number} ({self.label}{email}{workspace})"


def _private_dir(path: Path) -> None:
    if is_link(path):
        raise CodexError("Refusing a linked Codex profile directory.")
    path.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise CodexError("Codex profile directory must be private (mode 0700).")


def _read_json(path: Path):
    try:
        return json.loads(path.read_bytes())
    except (ValueError, RecursionError):
        raise CodexError("Cannot read Codex account metadata.") from None


def _lock(path: Path, timeout: float = 1) -> FileLock:
    if is_link(path):
        raise CodexError("Refusing a linked Codex lock file.")
    return FileLock(path, timeout=timeout)


@contextmanager
def _auth_locks(home: Path, timeout: float = 1):
    # Codex 0.177 creates both files. Don't wait on a network refresh.
    with _lock(home / "auth.json.lock", timeout), _lock(home / "auth.lock", timeout):
        yield


def _seed_config(home: Path, profile: Path) -> None:
    # Copy only presentation/model preferences. A config symlink would share
    # project trust decisions and could expose per-account environment keys.
    path = profile / "config.toml"
    if path.is_symlink():
        raise CodexError("Refusing a linked Codex profile config.")
    if not path.exists():
        settings = read_config(home)
        lines = ['cli_auth_credentials_store = "file"']
        for name in ("model", "model_reasoning_effort", "personality", "verbosity"):
            value = settings.get(name)
            if isinstance(value, str):
                lines.append(f"{name} = {json.dumps(value, ensure_ascii=False)}")
        atomic_write_text(path, "\n".join(lines) + "\n", follow_symlinks=False)
    check_storage(profile)


def _env(home: Path) -> dict[str, str]:
    env = dict(os.environ, CODEX_HOME=str(home))
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        env.pop(name, None)
    return env


def needs_sign_in(number: int | str) -> str:
    """How a skipped account is named, with the command that repairs it."""
    return f"Account-{number} (re-login needed, run cswap codex login {number})"


def sign_in_again(numbers: list) -> str:
    return "Log in again with: " + " or ".join(f"cswap codex login {n}" for n in numbers)


def _no_login(account: Account) -> str:
    return f"The saved login is missing or belongs to another account. {sign_in_again([account.number])}"


def _same_tokens(doc: dict, login: Login) -> bool:
    new, old = doc.get("tokens"), json.loads(login.raw)["tokens"]
    return isinstance(new, dict) and all(new.get(name) == old.get(name) for name in ("access_token", "refresh_token"))


class Store:
    def __init__(self) -> None:
        self.home = codex_home()
        self.root = self.home / ".cswap"
        self.index = self.root / "accounts.json"
        self.journal = self.root / "switch.json"
        self._reservation = self.root / "hot-reload.json"
        self.accounts: list[Account] = []
        self.switched = False  # whether the last switch() changed the live login
        self.skipped: list[Account] = []  # passed over by the last rotation: dead logins

    def profile(self, uid: str) -> Path:
        if not isinstance(uid, str) or not re.fullmatch("[0-9a-f]{64}", uid):
            raise CodexError("Invalid Codex account ID.")
        path = self.root / uid
        if is_link(path):
            raise CodexError("Refusing a linked Codex profile.")
        return path

    @contextmanager
    def locked(self):
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private_dir(self.root)
        # Outlasts a switch that waits for a renewal.
        with _lock(self.root / "accounts.lock", timeout=_RENEWAL_WAIT_S + 2):
            # Do not race a development build operating on this same store.
            if self._reservation.exists():
                lease = _read_json(self._reservation)
                if not isinstance(lease, dict) or type(lease.get("pid")) is not int:
                    raise CodexError("Invalid Codex switch reservation.")
                if is_pid_alive(lease["pid"]):
                    raise CodexError("Another Codex switch is in progress. Retry shortly.")
            try:
                rows = _read_json(self.index) if self.index.exists() else []
                if not isinstance(rows, list):
                    raise ValueError
                self.accounts = [Account(**row) for row in rows]
                for a in self.accounts:
                    self.profile(a.uid)
                    if (type(a.number) is not int or a.number < 1 or type(a.disabled) is not bool
                            or not all(isinstance(s, str) and s.isprintable()
                                       for s in (a.email, a.alias, a.workspace))):
                        raise ValueError
                    if a.threshold is not None:
                        a.threshold = normalize_account_threshold(a.threshold)
                    a.priority = normalize_account_priority(a.priority)
                if (len({a.uid for a in self.accounts}) != len(self.accounts)
                        or len({a.number for a in self.accounts}) != len(self.accounts)):
                    raise ValueError
            except (TypeError, ValueError):
                raise CodexError("Invalid Codex account index.") from None
            if self.journal.exists():
                with _auth_locks(self.home):
                    self._recover()
            yield

    @contextmanager
    def _profile_locks(self, *uids: str | None):
        # The index and live home come first. Lock saved homes in ID order.
        with ExitStack() as stack:
            for uid in sorted({uid for uid in uids if uid is not None}):
                profile = self.profile(uid)
                _private_dir(profile)
                self._idle(uid)
                stack.enter_context(_auth_locks(profile))
            yield

    def _save(self) -> None:
        # cswap 0.3.0 and older refuse a row with a field they don't know.
        rows = [{name: value for name, value in asdict(a).items()
                 if value or name not in ("threshold", "priority")} for a in self.accounts]
        atomic_write_text(self.index, json.dumps(rows, indent=2), follow_symlinks=False)

    def resolve(self, name: str) -> Account:
        matches = [a for a in self.accounts if name and name.casefold() in
                   (str(a.number), a.alias.casefold(), a.email.casefold())]
        if len(matches) > 1:
            raise CodexError("Multiple Codex workspaces match. Use a slot or alias.")
        if not matches:
            raise CodexError("Unknown Codex account. See 'cswap codex list'.")
        return matches[0]

    def _set_alias(self, account: Account, alias: str) -> None:
        if alias and not re.fullmatch(r"[\w][\w.-]{0,63}", alias):
            raise CodexError("Use letters, digits, underscores, dots or hyphens for an alias.")
        if alias and (alias.isdecimal() or any(a != account and a.alias.casefold() == alias.casefold()
                                             for a in self.accounts)):
            raise CodexError("Codex alias is numeric or already taken.")
        account.alias = alias

    def _register(self, login: Login, alias: str, *, live: bool) -> Account:
        account = next((a for a in self.accounts if a.uid == login.uid), None)
        profile = self.profile(login.uid)
        _private_dir(profile)
        self._idle(login.uid)
        with _auth_locks(profile):
            return self._save_login(profile, account, login, alias, live=live)

    def _save_login(self, profile: Path, account: Account | None, login: Login,
                    alias: str, *, live: bool) -> Account:
        existing = Login.read(profile)
        if existing and (live or not account):
            raise CodexError("Conflicting saved Codex login. Refusing to overwrite it.")
        if account:
            self._keep_only_copy(account, existing)
        new_account = account is None
        if not account:
            number = max((a.number for a in self.accounts), default=0) + 1
            account = Account(number, login.uid, login.email, login.workspace)
            self.accounts.append(account)
        if alias:
            self._set_alias(account, alias)
        if live:
            self._save()
            return account
        path = profile / "auth.json"
        if new_account:
            self._record_edit(account, "register")
        atomic_write_bytes(path, login.raw, follow_symlinks=False)
        try:
            self._save()
        except OSError:
            if existing:
                atomic_write_bytes(path, existing.raw, follow_symlinks=False)
            else:
                path.unlink()
            raise
        if new_account:
            self.journal.unlink()
        with suppress(OSError):  # it is about the login just replaced
            (profile / "renewal.json").unlink(missing_ok=True)
        return account

    def _keep_only_copy(self, account: Account, saved: Login | None) -> None:
        """Refuse to replace or delete ``saved``, the login in ``account``'s profile, if
        it is another account's and that account has no working login of its own. Signing
        in as someone else inside ``run`` leaves one there."""
        if not saved or saved.uid == account.uid:
            return
        with suppress(CodexError):
            live = Login.read(self.home)
            if live and live.uid == saved.uid:
                return
        owner = next((a for a in self.accounts if a.uid == saved.uid), None)
        with suppress(CodexError):
            own = Login.read(self.profile(owner.uid)) if owner else None
            if own and own.uid == owner.uid and not self.is_dead(own):
                return
        name = f"Account-{owner.number} ({owner.label})" if owner else saved.email or "another account"
        command = f"cswap codex login {owner.number}" if owner else "cswap codex login"
        if not saved.workspace:
            name, command = name if owner else "an API key", command + " --with-api-key"
        raise CodexError(
            f"Account-{account.number} ({account.label}) holds the only saved login of {name}. "
            f"Nothing changed. Save that one first with: {command}. Then run this again.")

    def add(self, alias: str = "") -> Account:
        check_storage(self.home)
        with self.locked(), _auth_locks(self.home):
            login = Login.read(self.home)
            if not login:
                raise CodexError("No file-backed Codex login. Use 'cswap codex login'.")
            return self._register(login, alias, live=True)

    def login(self, target: str | None, alias: str, method: str | None, key: str | None) -> Account:
        # Don't hold any lock across the browser/device flow. Check the selected
        # slot again afterwards in case someone removed or changed it meanwhile.
        with self.locked():
            account = self.resolve(target) if target else None
            expected = account.uid if account else None
            if account:
                self._keep_only_copy(account, Login.read(self.profile(expected)))
        with tempfile.TemporaryDirectory(dir=self.root, prefix="signin-") as scratch:
            home = Path(scratch)
            cmd = ["codex", "login", "-c", 'cli_auth_credentials_store="file"']
            if method:
                cmd.append(method)
            result = subprocess.run(cmd, env=_env(home), input=key, text=True, cwd=home)
            if result.returncode:
                raise CodexError("Codex login failed or was cancelled.")
            login = Login.read(home)
            if not login or (expected and login.uid != expected):
                raise CodexError("Codex returned no matching file-backed login. Nothing changed.")
            with self.locked(), _auth_locks(self.home):
                if target and self.resolve(target).uid != expected:
                    raise CodexError("Codex account changed during sign-in.")
                current = Login.read(self.home)
                if current and current.uid == login.uid:
                    raise CodexError("Already live. Use 'cswap codex add' or sign in with plain Codex.")
                if not target and any(a.uid == login.uid for a in self.accounts):
                    raise CodexError("Already saved. Use 'cswap codex login <slot>' to replace it.")
                return self._register(login, alias, live=False)

    def _idle(self, uid: str) -> None:
        """Refuse if a ``run`` session is using this account, or may be."""
        if session := running.find(self.profile(uid) / "run.pid"):
            account = next((a for a in self.accounts if a.uid == uid), None)
            raise CodexError(session.refusal(f"Account-{account.number} ({account.label})" if account
                                             else "This Codex account"))

    def is_running(self, uid: str) -> bool:
        """Whether a ``run`` session is using this account, or may be."""
        return running.find(self.profile(uid) / "run.pid") is not None

    def _record_edit(self, account: Account, action: str) -> None:
        # Recovery needs only the ID: restore an interrupted registration
        # without an alias, or finish removal if the credential is gone.
        atomic_write_text(self.journal, json.dumps({"action": action, "uid": account.uid}),
                          follow_symlinks=False)

    def _recover(self) -> None:
        txn = _read_json(self.journal)
        if isinstance(txn, dict) and txn.get("action") in ("register", "remove"):
            uid = txn.get("uid")
            profile = self.profile(uid)
            with self._profile_locks(uid):
                saved = Login.read(profile)
                live = Login.read(self.home)
                if (saved and saved.uid != uid and txn["action"] == "register") or (live and live.uid == uid):
                    raise CodexError("Codex login changed during recovery. No files removed.")
                account = next((a for a in self.accounts if a.uid == uid), None)
                if txn["action"] == "register" and saved and not account:
                    number = max((a.number for a in self.accounts), default=0) + 1
                    self.accounts.append(Account(number, uid, saved.email, saved.workspace))
                    self._save()
                elif txn["action"] == "remove" and not saved and account:
                    (profile / "renewal.json").unlink(missing_ok=True)
                    self.accounts.remove(account)
                    self._save()
                self.journal.unlink()
            return
        if isinstance(txn, dict) and txn.get("action") == "collect":
            with self._profile_locks(txn.get("uid")):
                self._collect(txn.get("uid"))
            return
        if not isinstance(txn, dict) or not {"from", "to"} <= txn.keys():
            raise CodexError("Invalid Codex switch journal.")
        old, new = txn["from"], txn["to"]
        if not isinstance(new, str) or (old is not None and not isinstance(old, str)):
            raise CodexError("Invalid Codex switch journal.")
        with self._profile_locks(old, new):
            self._recover_switch(old, new)

    def _recover_switch(self, old: str | None, new: str) -> None:
        source = self.profile(new) / "auth.json"
        live = Login.read(self.home)
        if live and live.uid == new and not source.exists():
            self.journal.unlink()
            return
        if (live.uid if live else None) == old and source.exists():
            if old:
                staged = self.profile(old) / "auth.json"
                if staged.exists():
                    if staged.is_symlink() or staged.read_bytes() != live.raw:
                        raise CodexError("Codex login changed during recovery. No files removed.")
                    staged.unlink()
            self.journal.unlink()
            return
        raise CodexError("Cannot safely recover interrupted Codex switch. No files removed.")

    def _pick(self, target: str | None, old: str | None) -> Account:
        if target:
            account = self.resolve(target)
        else:
            start = next((i + 1 for i, a in enumerate(self.accounts) if a.uid == old), 0)
            ordered = self.accounts[start:] + self.accounts[:start]
            account, self.skipped = None, []
            for candidate in ordered:
                if candidate.disabled or candidate.uid == old:
                    continue
                if not self._needs_sign_in(candidate.uid):
                    account = candidate
                    break
                self.skipped.append(candidate)
            if not account and self.skipped:
                raise CodexError("No other Codex account can be switched to. "
                                 + sign_in_again([a.number for a in self.skipped]))
            if not account:
                raise CodexError("No other enabled Codex accounts.")
        return account

    def _needs_sign_in(self, uid: str) -> bool:
        """Whether a saved login is missing or known to be dead, or its renewal
        brought one that doesn't match. Asks no server. One that can't be read
        is left for the switch to report."""
        try:
            login = Login.read(self.profile(uid))
            if not login or login.uid != uid or self.is_dead(login):
                return True
            renewed = self._last_renewal(login).get("renewed")
        except (CodexError, OSError):
            return False
        return bool(renewed) and not self._match(login, renewed)

    def switch(self, target: str | None = None, *, expected: str | None = None) -> Account:
        self.switched = False
        check_storage(self.home)
        with self.locked(), ExitStack() as native:
            native.enter_context(_auth_locks(self.home))
            live = Login.read(self.home)
            old = live.uid if live else None
            if old and not any(a.uid == old for a in self.accounts):
                raise CodexError("Unmanaged Codex login. Run 'cswap codex add' before switching.")
            account = self._pick(target, old)
            if expected and account.uid != expected:
                raise CodexError("Codex account changed. Refresh and try again.")
            if account.uid == old:
                return account
            profile = self.profile(account.uid)
            self._idle(account.uid)
            if not profile.is_dir():
                raise CodexError(_no_login(account))
            with self._profile_locks(old, account.uid):
                incoming = self._saved(account.uid)
                if not incoming or incoming.uid != account.uid:
                    raise CodexError(_no_login(account))
                if live:
                    outgoing = self.profile(old)
                    if Login.read(outgoing):
                        raise CodexError("Conflicting Codex logins. Refusing to overwrite either.")
                atomic_write_text(self.journal, json.dumps({"from": old, "to": account.uid}),
                                  follow_symlinks=False)
                try:
                    if live:
                        atomic_write_bytes(outgoing / "auth.json", live.raw, follow_symlinks=False)
                    source = profile / "auth.json"
                    source.chmod(0o600)
                    replace_with_retry(source, self.home / "auth.json")
                except BaseException:
                    self._recover_switch(old, account.uid)
                    raise
                self.switched = True
                if live and live.renewal_due and incoming.access:  # not for an API key
                    self._catch_renewal(live, incoming, native)
                else:
                    self.journal.unlink()
                return account

    def _catch_renewal(self, login: Login, incoming: Login, native: ExitStack) -> None:
        """Keep the new tokens if Codex is renewing the outgoing ``login`` right now.
        ``incoming`` is what the live file holds, as no one else can write it yet.

        Nothing here can fail the switch, which is done. What stays unfinished
        is in the journal, and the next command finishes it.
        """
        path = self.home / "auth.json"
        with suppress(ClaudeSwitchError, OSError):
            atomic_write_text(self.journal, json.dumps({"action": "collect", "uid": login.uid}),
                              follow_symlinks=False)
            # Not read back: on Windows that can fail right after the switch, and Codex
            # would find no place for the new tokens.
            doc = json.loads(incoming.raw)
            doc["other_sessions"] = [json.loads(login.raw) | {"cswap": True}]
            atomic_write_text(path, json.dumps(doc, indent=2), follow_symlinks=False)
            native.close()  # Codex needs these locks to save
            try:
                until = time.monotonic() + _RENEWAL_WAIT_S
                while time.monotonic() < until:
                    with suppress(CodexError, OSError):  # Windows: the file is being replaced
                        copy = self._copy()[1]
                        if not copy or not _same_tokens(copy, login):
                            break
                    time.sleep(0.05)
            finally:
                with _auth_locks(self.home):
                    self._collect(login.uid)

    def _copy(self) -> tuple[dict, dict | None]:
        """The live file, and the outgoing login that a switch left in it."""
        path = self.home / "auth.json"
        doc = _read_json(path) if path.exists() else {}
        others = doc.get("other_sessions") if isinstance(doc, dict) else None
        if isinstance(others, list) and len(others) == 1 and isinstance(others[0], dict):
            return doc, others[0] if others[0].get("cswap") else None
        return doc, None

    def _collect(self, uid: str) -> None:
        """Take the outgoing login out of the live file, and save it if Codex renewed
        it. One that can't be used is dropped, and the saved login stays. The caller
        holds the write locks of both homes."""
        doc, copy = self._copy()
        if copy:
            del copy["cswap"], doc["other_sessions"]
            saved, renewed = Login.read(self.profile(uid)), json.dumps(copy, indent=2)
            changed = (saved and saved.uid == uid and not _same_tokens(copy, saved)
                       and self._match(saved, renewed))
            if changed:
                # Kept here first, so it is never only in memory.
                self._note_renewal(saved, renewed=renewed)
            atomic_write_text(self.home / "auth.json", json.dumps(doc, indent=2), follow_symlinks=False)
            if changed:
                with suppress(refresh.Unsaved, OSError):  # the next check saves it
                    self._save_renewed(saved, renewed)
        self.journal.unlink()

    def edit(self, target: str, action: str, value: str | None = "", *, expected: str | None = None) -> Account:
        """``value`` is the new alias, threshold or priority. An empty one clears it."""
        with self.locked():
            account = self.resolve(target)
            if expected and account.uid != expected:
                raise CodexError("Codex account changed. Try again.")
            if action == "remove":
                profile = self.profile(account.uid)
                with _auth_locks(self.home), self._profile_locks(account.uid):
                    live = Login.read(self.home)
                    if live and live.uid == account.uid:
                        raise CodexError("Switch away from the live Codex account first.")
                    saved = Login.read(profile)
                    self._keep_only_copy(account, saved)
                    # Unlink only the login, never the conversation history.
                    self._record_edit(account, "remove")
                    (profile / "auth.json").unlink(missing_ok=True)
                    (profile / "renewal.json").unlink(missing_ok=True)  # can hold a renewed login
                    self.accounts.remove(account)
                    self._save()
                    self.journal.unlink()
                    return account
            elif action == "alias":
                self._set_alias(account, value)
            elif action in ("threshold", "priority"):
                normalize = {"threshold": normalize_account_threshold, "priority": normalize_account_priority}
                try:
                    setattr(account, action, normalize[action](value) if value else getattr(Account, action))
                except ValueError as exc:
                    raise CodexError(str(exc)) from None
            elif action in ("disable", "enable"):
                account.disabled = action == "disable"
            else:
                raise CodexError("Unknown Codex account action.")
            self._save()
            return account

    def _last_renewal(self, login: Login) -> dict:
        """What the last try to renew exactly this login left behind: ``dead``,
        ``retryAt``, ``openCodex`` if it was left to a Codex that is open, or
        ``renewed``, the new login if it isn't saved yet."""
        path = self.profile(login.uid) / "renewal.json"
        last = _read_json(path) if path.exists() else None
        if isinstance(last, dict) and last.get("login") == hashlib.sha256(login.raw).hexdigest():
            return last
        return {}

    def is_dead(self, login: Login) -> bool:
        """Whether the server has refused to renew this login for good."""
        return self._renewal_left(login, "dead")

    def is_unsaved(self, login: Login) -> bool:
        """Whether this login was renewed, but the new one isn't in its place yet."""
        return self._renewal_left(login, "renewed")

    def is_left_to_codex(self, login: Login) -> bool:
        """Whether this login in use wasn't renewed because a separate Codex is open."""
        return self._renewal_left(login, "openCodex")

    def _renewal_left(self, login: Login, key: str) -> bool:
        try:
            return bool(self._last_renewal(login).get(key))
        except (CodexError, OSError):
            return False

    def _note_renewal(self, login: Login, **outcome) -> None:
        doc = {"login": hashlib.sha256(login.raw).hexdigest(), **outcome}
        atomic_write_text(self.profile(login.uid) / "renewal.json", json.dumps(doc),
                          follow_symlinks=False)

    def _saved(self, uid: str) -> Login | None:
        """The saved login, after finishing a renewal that couldn't be saved.
        The caller holds its write locks."""
        login = Login.read(self.profile(uid))
        if login and login.uid == uid and (renewed := self._last_renewal(login).get("renewed")):
            return self._save_renewed(login, renewed)
        return login

    @staticmethod
    def _match(login: Login, renewed: str) -> Login | None:
        """The renewed login, if it can be read and belongs to the same account."""
        with suppress(CodexError):
            new = Login.parse(renewed.encode())
            if new.uid == login.uid:
                return new
        return None

    def _save_renewed(self, login: Login, renewed: str) -> Login:
        new = self._match(login, renewed)
        if not new:
            raise refresh.Unsaved(refresh.NO_MATCH)
        try:
            atomic_write_bytes(self.profile(login.uid) / "auth.json", new.raw, follow_symlinks=False)
        except OSError:
            if self.is_unsaved(login):
                raise refresh.Unsaved("cswap will try again", "It is kept for the next try. Check the disk "
                                      "space and file permissions, then run this again.") from None
            # It couldn't be kept either, and the saved one is spent.
            number = next((a.number for a in self.accounts if a.uid == login.uid), "<slot>")
            raise refresh.Unsaved("sign in again once the disk is writable", "Check the disk space and file "
                                  f"permissions. {sign_in_again([number])}") from None
        with suppress(OSError):
            # If the new login is refused too, renewing it on every check won't help.
            self._note_renewal(new, retryAt=time.time() + 3600)
        return new

    def renew(self, seen: Login) -> Login | None:
        """Renew an expired login. None means it was left alone or try again later.

        Codex renews the login in use, see ``by_codex``. It holds that one in memory and
        takes no lock while it renews, so a renewal here could spend the token Codex
        is sending.

        The refresh token is spent by the request, so its write locks stay held
        until the successor is saved. The index lock doesn't: other accounts
        must not wait for the network.
        """
        with ExitStack() as held:
            with self.locked():
                check_storage(self.home)
                current = Login.read(self.home)
                in_use = current is not None and current.uid == seen.uid
                profile = self.profile(seen.uid)
                _private_dir(profile)
                if in_use:
                    open_sessions = [running.find(self.profile(a.uid) / "run.pid") for a in self.accounts]
                else:
                    self._idle(seen.uid)
                    # A switch needs this lock too, so the login stays a saved one.
                    # Someone else is on it: don't make the index wait for them.
                    held.enter_context(_auth_locks(profile, timeout=0))
            if in_use:
                return self._renew_in_use(seen, {s.pid for s in open_sessions if s and s.sure})
            login = self._saved(seen.uid)
            if not login or login.uid != seen.uid:
                return None
            if login.raw != seen.raw and not login.expired:
                return login  # renewed meanwhile
            if not refresh.can_renew(login.raw):
                return None
            last = self._last_renewal(login)
            if last.get("dead"):
                raise refresh.DeadLogin
            if time.time() < last.get("retryAt", 0):
                return None
            # Written first: if this fails, so would keeping the new login.
            self._note_renewal(login, retryAt=time.time() + 60)
            try:
                raw = refresh.renew(login.raw)
            except refresh.DeadLogin:
                self._note_renewal(login, dead=True)
                raise
            if raw is None:
                return None
            # The old token is spent. Keep the new login before anything else can fail.
            with suppress(OSError):
                self._note_renewal(login, renewed=raw.decode())
            return self._save_renewed(login, raw.decode())

    def _renew_in_use(self, seen: Login, sessions: set[int]) -> Login | None:
        """A switch meanwhile is safe: it waits for a renewal, see ``_catch_renewal``."""
        with _lock(self.root / "renewal.lock", timeout=by_codex.WAIT_S):  # one question at a time
            login = Login.read(self.home)
            if not login or login.uid != seen.uid:
                return None
            if not login.expired:  # renewed meanwhile, or refused before its time
                return login if login != seen else None
            if not login.renewal_due:  # no refresh token
                return None
            last = self._last_renewal(login)
            if last.get("dead"):
                raise refresh.DeadLogin
            if time.time() < last.get("retryAt", 0):
                return None
            self._note_renewal(login, retryAt=time.time() + _ASK_AGAIN_S)
            try:
                refused = by_codex.renew(login, _env(self.home), sessions)
            except by_codex.OpenCodex:
                self._note_renewal(login, openCodex=True)
                return None
            now = Login.read(self.home)
            if now and now.uid == seen.uid and not now.expired:
                return now
            if refused and now == login:
                self._note_renewal(login, dead=True)
                raise refresh.DeadLogin
            return None

    def run(self, target: str, args: list[str]) -> int:
        # Never interpret arbitrary subcommands or config overrides in a
        # home that contains the only copy of a saved login.
        if args and args != ["--version"]:
            if args[0] != "exec":
                raise CodexError("Use an interactive session or 'exec [--json] [prompt]'.")
            prompt = args[2:] if args[1:2] == ["--json"] else args[1:]
            if len(prompt) > 1 or (prompt and prompt[0].startswith("-")):
                raise CodexError("Expected 'exec [--json] [prompt]' without config overrides.")
            if prompt:
                args = [*args[:-1], "--", *prompt]
        with self.locked():
            seen = Login.read(self.profile(self.resolve(target).uid))
        if seen and seen.renewal_due:
            # Codex would renew it as soon as it starts, and only say that it failed.
            with suppress(refresh.DeadLogin, LockError):
                self.renew(seen)
        with self.locked():
            account = self.resolve(target)
            profile = self.profile(account.uid)
            self._idle(account.uid)
            live = Login.read(self.home)
            if live and live.uid == account.uid:
                raise CodexError("Use plain 'codex' for the live login or switch away first.")
            with _auth_locks(profile):  # a renewal in flight is about to replace this login
                login = self._saved(account.uid)
            if not login or login.uid != account.uid:
                raise CodexError(_no_login(account))
            if self.is_dead(login):  # this exact login, not one that was saved since
                raise CodexError(f"Account-{account.number} ({account.label}): the token endpoint refused the "
                                 "saved login, so no session can start from it. The session profile was left "
                                 f"as it is. Sign in again with: cswap codex login {account.number}")
            _seed_config(self.home, profile)
            pid_file = profile / "run.pid"
            entry = running.enter(pid_file, os.getpid(), starting=True)
            try:
                child = subprocess.Popen(["codex", "--no-daemon", *args], env=_env(profile))
            except Exception:  # not Ctrl-C, which can come after Codex started
                running.leave(pid_file, entry)
                raise
            with suppress(OSError):  # else the account stays entered under cswap itself
                entry = running.enter(pid_file, child.pid)
        try:
            return child.wait()
        finally:
            if child.poll() is not None:
                with self.locked():
                    running.leave(pid_file, entry)
