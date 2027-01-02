"""The claude-swap Textual application.

Owns the snapshot poll loop and every mutating action (switch/add/remove),
so the dashboard, the auto view, and the command palette all drive the same
code paths. Blocking switcher work always runs in thread workers — the UI
loop never touches file locks, keychain subprocesses, or the network.
"""

from __future__ import annotations

import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from functools import partial

from textual.app import App, SuspendNotSupported
from textual.binding import Binding
from textual.reactive import reactive
from textual.worker import WorkerState

from claude_swap import codex, printer
from claude_swap.codex import CodexError, auto, daemon, proxy, views as codex_views
from claude_swap.codex.store import Account, Store
from claude_swap.exceptions import SwitchError
from claude_swap.models import AccountSnapshot, AccountsSnapshot, org_tag_shown
from claude_swap.snapshot_source import account_identity
from claude_swap.settings import load_settings, load_ui_settings, set_setting
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.tui.autoview import AutoScreen
from claude_swap.tui.dashboard import DashboardScreen, WatchScreen
from claude_swap.tui.data import ActionResult, SnapshotSource, format_duration, run_action
from claude_swap.tui.modals import AddTokenModal, ConfirmModal, OutputModal, TokenForm
from claude_swap.tui.theme import CSWAP_DARK, CSWAP_LIGHT, INFO
from claude_swap.tui.widgets import usage_label_width


@contextmanager
def _ctrl_c_interrupts():
    """Raise KeyboardInterrupt on Ctrl-C. asyncio's own handler ends the app instead."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


class CswapApp(App):
    """claude-swap interactive dashboard."""

    TITLE = "claudex-swap"
    CSS_PATH = "cswap.tcss"
    # No command palette: actions live in the dashboard's nested menu, in
    # their own context — not in a global searchable list.
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("n", "switch_codex_now", "Switch Codex now"),
        Binding("ctrl+t", "toggle_theme", "Theme"),
    ]

    POLL_INTERVAL_S = 3.0  # matches the old watch view's recapture cadence
    # Snapshot age stays hidden while polling is healthy (age never exceeds
    # ~POLL_INTERVAL_S); past this it surfaces as a staleness alarm. 60s also
    # keeps format_duration in whole minutes, so the note never ticks per
    # second.
    SNAPSHOT_AGE_NOTE_S = 60.0

    codex_view: reactive[dict | None] = reactive(None)
    snapshot: reactive[AccountsSnapshot | None] = reactive(None)
    # The accounts a switch could move to: slot numbers for Claude,
    # "codex:<uid>" for Codex. None while still loading with none found yet.
    switch_targets: reactive[frozenset[str] | None] = reactive(None, bindings=True)
    refresh_status: reactive[str] = reactive("")
    busy: reactive[bool] = reactive(False)

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        *,
        start: str = "dashboard",
        detected: str | None = None,
        include_codex: bool = True,
    ) -> None:
        super().__init__()
        self.switcher = switcher
        # "dashboard" | "watch" (`cswap watch`) | "auto" (`cswap tui --auto`)
        self._start = start
        self._detected = detected  # terminal background sensed pre-driver, or None
        self.source = SnapshotSource(switcher)
        self._codex_refreshing = False
        self._proxy_changed: proxy.Answer | None = None  # while a refresh was under way
        self._include_codex = include_codex
        self._store_only = False
        self._full_next = False
        self._normal_refreshing = False
        self._store_refreshing = False
        self._normal_started_at: float | None = None
        self._refresh_generation = 0
        self._applied_generation = 0
        self._codex_known = not include_codex
        self._last_refresh_error = ""
        # The auto-switch lines, drawn as ticks on the status strip's bars
        # everywhere: the threshold on the 5h row, the weekly line (when
        # set) on the 7d and per-model rows. An account's own threshold goes
        # before the global one. Missing/invalid settings fall back to the default.
        try:
            loaded = load_settings(switcher.backup_dir)
            self.threshold_pct: float | None = loaded.threshold
            self.weekly_threshold_pct: float | None = loaded.weekly_threshold
        except Exception:
            self.threshold_pct = None
            self.weekly_threshold_pct = None
        try:
            ui = load_ui_settings(switcher.backup_dir)
            self._theme_name, self.org_tag = ui.theme, ui.org_tag
        except Exception:
            self._theme_name, self.org_tag = "auto", "auto"

    def get_theme_variable_defaults(self) -> dict[str, str]:
        # cswap.tcss is parsed before on_mount registers the themes defining this.
        return {"info": INFO}

    def on_mount(self) -> None:
        self.register_theme(CSWAP_DARK)
        self.register_theme(CSWAP_LIGHT)
        resolved = self._resolved_theme()
        # We own the theme; $TEXTUAL_THEME is intentionally not honoured.
        self.theme = f"cswap-{resolved}"
        printer.set_theme(resolved)
        self.push_screen(DashboardScreen())
        if self._start == "watch":
            # Stacked over the dashboard so Esc lands there, not on exit.
            self.push_screen(WatchScreen())
        elif self._start == "auto":
            # Only `cswap tui --auto` goes LIVE; the menu route stays dry-run.
            self.push_screen(AutoScreen(start_live=True))
        self.set_interval(self.POLL_INTERVAL_S, self._tick)
        self.set_interval(1.0, self._update_refresh_status)
        self._tick()

    # -- snapshot poll loop ---------------------------------------------------

    def _tick(self) -> None:
        """Start one eligible refresh lane.

        Normal mode prefers the fetch-enabled lane. When that lane is blocked,
        the poll tick may still observe another process's store update through
        one store-only lane. Auto mode already has an engine fetching, so it
        launches only store-only snapshots.
        """
        if self._include_codex and not self._codex_refreshing:
            self._codex_refreshing = True
            self.run_worker(
                partial(self._codex_refresh, self._full_next), thread=True,
                group="codex-refresh", exit_on_error=False,
            )
        if self._store_only:
            self._start_store_refresh()
        elif not self._normal_refreshing:
            full, self._full_next = self._full_next, False
            self._start_normal_refresh(full=full)
        else:
            self._start_store_refresh()

    def _codex_refresh(self, full: bool) -> None:
        view = None
        if codex.configured():
            view = codex_views.snapshot(reuse_s=0 if full else codex_views.REUSE_S, internal=True)
            view["notice"] = auto.notice()
        self.call_from_thread(self._apply_codex, view)

    def _apply_codex(self, view: dict | None) -> None:
        self._codex_refreshing = False
        waited = self.waiting_codex_row
        changed, self._proxy_changed = self._proxy_changed, None
        if changed and view and "proxy" in view:
            # The proxy may have been asked before it was changed.
            codex_views.mark_proxy(view, changed, internal=True)
        self.codex_view = view
        self._codex_known = True
        self._update_switch_targets()
        if (self.waiting_codex_row is None) != (waited is None):
            self.refresh_bindings()

    @property
    def codex_listed(self) -> bool:
        return bool((self.codex_view or {}).get("accounts"))

    @property
    def codex_offered(self) -> bool:
        """Whether Codex accounts can be added: some are listed, or Codex is installed."""
        return self.codex_listed or (self._include_codex and shutil.which("codex") is not None)

    @property
    def proxy_set_up(self) -> bool:
        return "proxy" in (self.codex_view or {})

    def codex_row(self, uid: str) -> dict | None:
        return next((r for r in (self.codex_view or {}).get("accounts", []) if r["uid"] == uid), None)

    @property
    def waiting_codex_row(self) -> dict | None:
        """The account an automatic Codex switch is waiting to use."""
        notice = (self.codex_view or {}).get("notice") or {}
        return self.codex_row(notice.get("to", ""))

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return action != "switch_codex_now" or self.waiting_codex_row is not None

    def name_claude(self, text: str) -> str:
        """Say "Claude account" in ``text`` while Codex accounts are listed too."""
        if not self.codex_listed:
            return text
        return re.sub(r"(?<!Codex )\b(?=[Aa]ccount([- ?]|$))", "Claude ", text, count=1)

    def _update_switch_targets(self) -> None:
        snap, view = self.snapshot, self.codex_view or {}
        targets = {a.number for a in (snap.accounts if snap else ()) if a.switchable and not a.is_active}
        targets |= {"codex:" + r["uid"] for r in view.get("accounts", []) if not r["active"]}
        # What only the proxy can switch to. The cursor starts on the others.
        targets |= {"proxy:codex:" + r["uid"] for r in view.get("accounts", [])
                    if r.get("onProxy") and not r["proxyActive"]}
        targets |= {"proxy:" + a["id"] for a in view.get("proxyOnly", []) if not a["active"]}
        known = snap is not None and self._codex_known
        self.switch_targets = frozenset(targets) if targets or known else None

    def _start_normal_refresh(self, *, full: bool) -> None:
        if self._normal_refreshing:
            return
        self._normal_refreshing = True
        self._normal_started_at = time.time()
        generation = self._next_refresh_generation()
        self._update_refresh_status()
        self.run_worker(
            partial(self._refresh_blocking, generation, "normal", full, False),
            thread=True,
            group="refresh-normal",
            exit_on_error=False,
            name="snapshot-refresh",
        )

    def _start_store_refresh(self) -> None:
        if self._store_refreshing:
            return
        self._store_refreshing = True
        generation = self._next_refresh_generation()
        self._update_refresh_status()
        self.run_worker(
            partial(self._refresh_blocking, generation, "store", False, True),
            thread=True,
            group="refresh-store",
            exit_on_error=False,
            name="snapshot-store-refresh",
        )

    def _next_refresh_generation(self) -> int:
        self._refresh_generation += 1
        return self._refresh_generation

    def _refresh_blocking(
        self, generation: int, lane: str, full: bool, store_only: bool
    ) -> None:
        snap = self.source.take(full=full, store_only=store_only)
        self.call_from_thread(self._apply_snapshot, generation, lane, snap)
        if self._store_only:
            self.source.refresh_plans()

    def _apply_snapshot(
        self, generation: int, lane: str, snap: AccountsSnapshot
    ) -> None:
        if lane == "normal":
            self._normal_refreshing = False
            self._normal_started_at = None
        else:
            self._store_refreshing = False
        self._last_refresh_error = ""
        if generation >= self._applied_generation:
            self._applied_generation = generation
            self.snapshot = snap
        elif self.snapshot is not None:
            # A later-started store repaint owns account metadata, but the
            # older worker may have completed a genuinely newer provider fetch.
            # SnapshotSource has already rejected per-account regressions, so
            # merge its canonical usage rows without restoring stale metadata.
            current = self.snapshot
            incoming = {acc.number: acc for acc in snap.accounts}
            accounts = tuple(
                replace(acc, usage=other.usage)
                if (
                    (other := incoming.get(acc.number)) is not None
                    and account_identity(acc) == account_identity(other)
                )
                else acc
                for acc in current.accounts
            )
            self.snapshot = replace(
                current,
                accounts=accounts,
                taken_at=max(current.taken_at, snap.taken_at),
            )
        self._update_switch_targets()
        self._update_refresh_status()

    def _update_refresh_status(self) -> None:
        parts: list[str] = []
        now = time.time()
        if self.snapshot is not None:
            age = max(0.0, now - self.snapshot.taken_at)
            if age >= self.SNAPSHOT_AGE_NOTE_S:
                parts.append(f"snapshot {format_duration(age)} ago")
        if self._normal_refreshing and self._normal_started_at is not None:
            elapsed = now - self._normal_started_at
            if elapsed >= self.POLL_INTERVAL_S:
                parts.append(f"refreshing {format_duration(elapsed)}")
        self.refresh_status = " · ".join(parts)

    def request_refresh(self, *, full: bool = False) -> None:
        if full:
            self._full_next = True
        self._tick()

    def set_store_only(self, value: bool) -> None:
        """Auto screen: the engine fetches, the poller only reads the store."""
        self._store_only = value
        self.request_refresh()

    def on_worker_state_changed(self, event) -> None:
        if event.state is not WorkerState.ERROR:
            return
        if event.worker.group == "codex-refresh":
            self._apply_codex({"accounts": [], "error": "Codex refresh failed."})
        elif event.worker.group in {"refresh-normal", "refresh-store"}:
            if event.worker.group == "refresh-normal":
                self._normal_refreshing = False
                self._normal_started_at = None
            else:
                self._store_refreshing = False
            self._update_refresh_status()
            msg = str(event.worker.error)
            if msg != self._last_refresh_error:
                self._last_refresh_error = msg
                lane = "store refresh" if event.worker.group == "refresh-store" else "refresh"
                self.notify(
                    f"{lane.capitalize()} failed: {msg}", severity="warning", timeout=6
                )
        elif event.worker.group == "action":
            self.busy = False
            self.notify(f"Action failed: {event.worker.error}", severity="error")
        elif event.worker.group == "engine":
            self.notify(
                f"Auto-switch engine stopped: {event.worker.error}",
                severity="error",
            )

    # -- mutating actions (single-flight, captured, off-thread) ---------------

    def _start_action(self, label: str, fn, *, show_output: bool = False) -> None:
        if self.busy:
            self.notify("Another action is still running", severity="warning")
            return
        self.busy = True
        self.run_worker(
            partial(self._action_blocking, label, fn, show_output),
            thread=True,
            group="action",
            exit_on_error=False,
            name=label,
        )

    def _action_blocking(self, label: str, fn, show_output: bool) -> None:
        result = run_action(fn)
        self.call_from_thread(self._action_done, label, result, show_output)

    def _action_done(
        self, label: str, result: ActionResult, show_output: bool
    ) -> None:
        self.busy = False
        self.request_refresh()
        if not result.ok:
            self.push_screen(OutputModal(f"{label} — failed", result.output))
            return
        payload = result.payload or {}
        to = payload.get("to") or {}
        target = to.get("email") or f"account {to.get('number')}"
        service = payload.get("service") or ("Claude" if self.codex_listed else "")
        if service:
            target = f"{service} · {target}"
        already = None
        if payload.get("reason") == "already-active":
            already = f"Already using {target}"
        if "codexRestart" in payload:
            uid = payload["codexRestart"]
            self.push_screen(
                ConfirmModal(daemon.PROMPT + "\n\nIf you cancel, use `codex --no-daemon`.",
                             title=already or "Codex login selected on disk", yes_label="Restart"),
                partial(self._restart_codex, uid),
            )
            return
        if "switched" in payload:
            if payload.get("switched"):
                self.notify(f"Switched to {target}", title="Switch")
            elif already:
                self.notify(already, title="No switch", severity="warning")
            else:
                reason = str(payload.get("reason") or "no switch performed")
                self.notify(reason, title="No switch", severity="warning")
            return
        if show_output and result.output.strip():
            self.push_screen(OutputModal(label, self.name_claude(result.output)))
        elif result.first_line:
            self.notify(self.name_claude(result.first_line))

    # -- account operations ----------------------------------------------------

    def _restart_codex(self, uid: str, confirmed: bool | None) -> None:
        def restart():
            daemon.restart(uid)
            print("Codex server restarted. Open Codex and check /status.")

        if confirmed:
            self._start_action("Restart Codex server", restart)

    def do_switch_codex(self, number: str, uid: str) -> None:
        def activate():
            store = Store()
            account = store.switch(number, expected=uid)
            result = {"service": "Codex", "switched": store.switched, "to": {"email": account.label}}
            if not store.switched:
                result["reason"] = "already-active"
            if (store.switched or daemon.may_be_stale()) and daemon.running():
                result["codexRestart"] = uid
            return result

        self._start_action(f"Switch to Codex account {number}", activate)

    def action_switch_codex_now(self) -> None:
        row = self.waiting_codex_row
        if row is None:
            return
        stops = self.codex_view["notice"].get("stops")

        def switch():
            auto.switch_now(row)
            print(f"Codex now uses {row['label']}.")

        self.push_screen(
            ConfirmModal(
                f"Switch Codex to {row['label']} without waiting?\n\n"
                "This restarts Codex's server. Running replies get up to a minute to "
                "finish, then are interrupted. Background commands stop"
                + (":\n" + "\n".join(stops) if stops else "."),
                title="Switch Codex now", yes_label="Switch",
            ),
            lambda confirmed: self._start_action("Switch Codex now", switch) if confirmed else None,
        )

    def do_switch_proxy(self, *, row: dict | None = None, only: dict | None = None) -> None:
        """Switch the Codex proxy to one of the listed accounts, or to one that
        only it has."""
        def pick(there: proxy.Accounts) -> proxy.ProxyAccount:
            if row:
                return proxy.login_for(there, row)
            account = next((a for a in there.accounts if a.id == only["id"]), None)
            if not account or (account.email, account.workspace) != only["identity"]:
                raise CodexError("The proxy account changed. Refresh and choose again.")
            if any(a.id != account.id and a.label.casefold() == account.label.casefold()
                   and a.workspace == account.workspace for a in there.accounts):
                raise CodexError("Cannot tell these proxy logins apart. Check them on the proxy.")
            return account

        def switch():
            remote = proxy.load(Store().root)
            if not remote:
                raise CodexError(proxy.NOT_SET_UP)
            try:
                there, switched = remote.use(pick)
            except proxy.ProxyError as exc:
                if not exc.sent:
                    raise
                self.call_from_thread(self._show_proxy, proxy.UNCERTAIN)
                self.call_from_thread(self.notify, str(exc), severity="warning")
                return
            self.call_from_thread(self._show_proxy, proxy.Answer("ok", there))
            name = only["email"] if only else codex_views.proxy_name(Store(), there.current)
            print(f"The proxy {'now' if switched else 'already'} uses {name}.")
            if note := codex_views.moves_on_note(there):
                self.call_from_thread(self.notify, note, severity="warning")

        if row or only:
            self._start_action("Switch the proxy", switch)

    def do_set_proxy_auto(self, on: bool) -> None:
        """Turn the proxy's own automatic switching on or off."""
        def change():
            remote = proxy.load(Store().root)
            if not remote:
                raise CodexError(proxy.NOT_SET_UP)
            try:
                there, _ = remote.set_auto(on)
            except proxy.ProxyError as exc:
                if not exc.sent:
                    raise
                self.call_from_thread(self._show_proxy, proxy.UNCERTAIN)
                self.call_from_thread(self.notify, str(exc), severity="warning")
                return
            self.call_from_thread(self._show_proxy, proxy.Answer("ok", there))
            print(f"Automatic switching on the proxy is now {'on' if on else 'off'}.")

        self._start_action("Automatic switching on the proxy", change)

    def _show_proxy(self, answer: proxy.Answer) -> None:
        """Repaint immediately, without waiting for the next usage check."""
        if self._codex_refreshing:
            self._proxy_changed = answer
        if self.proxy_set_up:
            view = dict(self.codex_view)
            view["accounts"] = [row.copy() for row in view["accounts"]]
            codex_views.mark_proxy(view, answer, internal=True)
            self.codex_view = view
            self._update_switch_targets()

    def _start_on_account(self, label: str, acc: AccountSnapshot, action: Callable) -> None:
        """Run ``action`` on the account the user chose, not on whichever one has
        its slot by now: a swap or move elsewhere can put another account there."""
        def run():
            _, email, org_uuid = self.switcher.resolve_account(acc.number)
            if (email, org_uuid) != (acc.email, acc.org_uuid):
                raise SwitchError(
                    f"Account {acc.number} is now {email}, not {acc.email}. Nothing was changed."
                )
            return action()

        self._start_action(label, run)

    def do_switch(self, acc: AccountSnapshot) -> None:
        self._start_on_account(
            f"Switch to account {acc.number}", acc,
            partial(self.switcher.switch_to, acc.number, json_output=True),
        )

    def action_switch_best(self) -> None:
        self._start_action(
            "Switch (best)",
            partial(self.switcher.switch, strategy="best", json_output=True),
        )

    def do_toggle_disabled(self, acc: AccountSnapshot) -> None:
        """Hold the account out of auto-rotation, or return it."""
        target = not acc.disabled
        verb = "Disable" if target else "Enable"
        self._start_on_account(
            self.name_claude(f"{verb} account {acc.number}"), acc,
            partial(self.switcher.set_account_disabled, acc.number, target),
        )

    def do_toggle_disabled_codex(self, uid: str) -> None:
        row = self.codex_row(uid)
        if row is None:
            return
        verb = "enable" if row["disabled"] else "disable"

        def toggle():
            account = Store().edit(row["number"], verb, expected=uid)
            print(f"{verb.capitalize()}d Codex Account-{account.number} ({account.label}).")

        self._start_action(f"{verb.capitalize()} Codex account {row['number']}", toggle)

    def confirm_remove_codex(self, uid: str) -> None:
        row = self.codex_row(uid)
        if row is None:
            return

        def remove():
            account = Store().edit(row["number"], "remove", expected=uid)
            print(f"Removed Codex Account-{account.number} ({account.label}).")

        label = f"Remove Codex account {row['number']}"
        name = Account(row["number"], uid, row["email"] or "", row["workspace"] or "", row["alias"] or "").full_name
        self.push_screen(
            ConfirmModal(
                f"Remove Codex {name}?\n\n"
                "Its saved login is deleted, but access is not revoked. Its "
                "conversations are kept.",
                title="Remove Codex account",
                yes_label="Remove",
            ),
            lambda confirmed: self._start_action(label, remove) if confirmed else None,
        )

    def confirm_remove(self, acc: AccountSnapshot) -> None:
        note = self.switcher.removal_note(acc.number)
        self.push_screen(
            ConfirmModal(
                self.name_claude(f"Remove account {acc.number} ({acc.email} [{acc.display_tag}])?\n\n")
                + "Its stored credentials and config backup are deleted, but access "
                "is not revoked."
                + (f"\n\n{note}" if note else ""),
                title=self.name_claude("Remove account"),
                yes_label="Remove",
            ),
            partial(self._on_remove_confirm, acc),
        )

    def _on_remove_confirm(self, acc: AccountSnapshot, confirmed: bool | None) -> None:
        if confirmed:
            self._start_action(
                self.name_claude(f"Remove account {acc.number}"),
                partial(
                    self.switcher.remove_account, acc.number, assume_yes=True, shown=acc.row
                ),
            )

    def action_add_current(self) -> None:
        self.push_screen(
            ConfirmModal(
                "Back up the current Claude Code login as a managed account?\n\n"
                "If this account is already managed, its stored credentials "
                "are refreshed in place.",
                title=self.name_claude("Add account"),
                yes_label="Add",
            ),
            self._on_add_confirm,
        )

    def _on_add_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._start_action(
                "Add current login",
                partial(self.switcher.add_account),
                show_output=True,
            )

    def action_add_signin(self) -> None:
        self.push_screen(
            ConfirmModal(
                "Sign in to another account through Claude Code?\n\n"
                "The dashboard steps aside and this terminal shows a sign-in "
                "link: open it in a private window, sign in, and paste the "
                "code back. The account you are using stays active.",
                title=self.name_claude("Add account"),
                yes_label="Sign in",
            ),
            self._on_signin_confirm,
        )

    def _on_signin_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._sign_in(
                self.name_claude("Sign in to another account"),
                self.switcher.login_account, "cswap login",
            )

    def _sign_in(self, label: str, sign_in, command: str) -> None:
        """Hand the terminal to ``sign_in`` and show what it reported.

        The one action that blocks the UI loop, on purpose: the service's
        sign-in is a terminal prompt, so the app is suspended until it
        returns. ``run_action`` captures what cswap prints for the result
        modal; the sign-in itself is a child process and writes to the
        terminal directly.
        """
        if self.busy:
            self.notify("Another action is still running", severity="warning")
            return
        error: Exception | None = None
        try:
            with self.suspend(), _ctrl_c_interrupts():
                # Caught in here: ``suspend`` takes the terminal back only
                # when its body returns.
                try:
                    result = run_action(sign_in)
                except Exception as exc:
                    error = exc
        except SuspendNotSupported:
            self.notify(
                f"This terminal cannot be handed over. Run: {command}",
                severity="warning",
            )
            return
        if error is not None:
            # The other actions run in a worker, and on_worker_state_changed
            # reports what it raised. Raised here, it would end the app.
            self.notify(f"Action failed: {error}", severity="error")
            return
        self._action_done(label, result, True)

    def action_add_codex_current(self) -> None:
        def add():
            account = Store().add()
            print(f"Saved Codex Account-{account.number} ({account.label}).")

        self.push_screen(
            ConfirmModal(
                "Save the login Codex is using now as a managed account?",
                title="Add Codex account",
                yes_label="Add",
            ),
            lambda confirmed: self._start_action("Add current Codex login", add) if confirmed else None,
        )

    def action_add_codex_signin(self, method: str | None = None) -> None:
        """Sign in through the browser, or with ``method`` as ``cswap codex login`` takes it."""

        def sign_in():
            try:
                account = Store().login(None, "", method, None)
            except KeyboardInterrupt:
                print("Sign-in cancelled. Nothing was changed.")
                return
            except (OSError, subprocess.SubprocessError):
                raise codex.CodexError("Cannot run Codex. Check that it is installed.") from None
            print(f"Saved Codex Account-{account.number} ({account.label}). Switch to it to use it.")

        self.push_screen(
            ConfirmModal(
                "Sign in to another account through Codex?\n\n"
                + (
                    "The dashboard steps aside while Codex shows a link and a "
                    "code. Open the link on any device and enter the code there. "
                    if method else
                    "The dashboard steps aside while Codex signs in through your "
                    "browser. "
                )
                + "The account you are using stays active.",
                title="Add Codex account",
                yes_label="Sign in",
            ),
            lambda confirmed: self._sign_in(
                "Sign in to another Codex account", sign_in,
                " ".join(filter(None, ("cswap codex login", method))),
            ) if confirmed else None,
        )

    def action_add_token(self) -> None:
        self.push_screen(AddTokenModal(), self._on_token_form)

    def _on_token_form(self, form: TokenForm | None) -> None:
        if form is None:
            return
        if form.slot is not None and self.snapshot is None:
            # Nothing has shown yet what the slot holds.
            self.notify(
                "The account list is still loading. Try again in a moment.",
                severity="warning",
            )
            return
        occupant = self._shown_row(str(form.slot))
        run = partial(
            self._start_action,
            self.name_claude("Add account from token"),
            partial(
                self.switcher.add_account_from_token,
                token=form.token,
                email=form.email,
                slot=form.slot,
                assume_yes=True,
                # A slot with no occupant was taken as free: checked as free.
                shown=None if form.slot is None else occupant or {},
            ),
            show_output=True,
        )
        if occupant is not None:
            self.push_screen(
                ConfirmModal(
                    f"{'Claude slot' if self.codex_listed else 'Slot'} {form.slot} "
                    f"is occupied by {occupant['email']}. Overwrite?",
                    title="Overwrite slot",
                    yes_label="Overwrite",
                ),
                lambda confirmed: run() if confirmed else None,
            )
        else:
            run()

    def _shown_row(self, number: str) -> dict | None:
        """The row the screen shows for slot ``number``, None without one."""
        accounts = self.snapshot.accounts if self.snapshot else ()
        return next((a.row for a in accounts if a.number == number), None)

    # -- navigation -------------------------------------------------------------

    def action_refresh_full(self) -> None:
        self.request_refresh(full=True)
        self.notify("Refreshing usage…", timeout=2)

    def action_open_auto(self) -> None:
        if isinstance(self.screen, AutoScreen):
            return
        self.push_screen(AutoScreen())

    def action_open_watch(self) -> None:
        if isinstance(self.screen, WatchScreen):
            return
        self.push_screen(WatchScreen())

    def tag_shown(self, acc: AccountSnapshot) -> bool:
        """Whether ``ui.orgTag`` draws ``acc``'s org tag in any TUI account view."""
        accounts = self.snapshot.accounts if self.snapshot else ()
        return org_tag_shown(self.org_tag, acc.email, [a.email for a in accounts])

    def codex_tag_shown(self, acc: AccountSnapshot) -> bool:
        """``tag_shown`` for a Codex card."""
        emails = [card.email for card in self._codex_cards()]
        return bool(acc.org_name) and org_tag_shown(self.org_tag, acc.email, emails)

    def _codex_cards(self) -> list[AccountSnapshot]:
        return [codex_views.card(row) for row in (self.codex_view or {}).get("accounts", [])]

    def usage_label_width(self) -> int:
        """The label column of a page with a card for every account, Claude and Codex."""
        accounts = self.snapshot.accounts if self.snapshot else ()
        return usage_label_width([
            *accounts, *self._codex_cards(), *codex_views.proxy_cards(self.codex_view or {})])

    # -- theme --------------------------------------------------------------

    def _resolved_theme(self) -> str:
        """Concrete 'dark'/'light' for the current setting; auto → detected → dark."""
        if self._theme_name == "auto":
            return self._detected or "dark"
        return self._theme_name

    def apply_theme(self, name: str) -> None:
        """Switch the live theme: TUI + captured printer output + persistence.

        ``name`` is the setting; ``auto`` resolves against the pre-driver
        detection (never re-probes mid-session)."""
        self._theme_name = name
        resolved = self._resolved_theme()
        self.theme = f"cswap-{resolved}"
        printer.set_theme(resolved)
        try:
            set_setting(self.switcher.backup_dir, "ui.theme", name)
        except Exception as exc:  # persistence is best-effort; never crash the UI
            self.notify(f"Could not save theme: {exc}", severity="warning")

    def action_toggle_theme(self) -> None:
        order = ("dark", "light", "auto")
        nxt = order[(order.index(self._theme_name) + 1) % len(order)]
        self.apply_theme(nxt)
        self.notify(f"Theme: {nxt}")
