"""The Codex half of the auto-switch screen: its engine, mode badge and next accounts,
and the switch for a proxy's own automatic switching.

Like Claude's half it opens in dry-run, goes live only when confirmed or started by
`cswap tui --auto`, and stops when the screen is left. The screen owns the settings
and the event log. The proxy's switch is different: it is saved on the proxy and
stays as it is.
"""

from __future__ import annotations

from dataclasses import replace

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Static

from claude_swap.autoswitch import AutoSwitchEvent
from claude_swap.codex import proxy
from claude_swap.codex.auto import CodexAutoSwitch
from claude_swap.codex.choose import unusable
from claude_swap.codex.views import card, limits, signed_out
from claude_swap.models import AccountsSnapshot
from claude_swap.tui.modals import ConfirmModal

_LIVE = """Go live? claudex-swap will switch your active Codex account \
automatically when the threshold is reached and no Codex session is working. \
It then restarts Codex's server, so that open sessions use the new account.

(Same behavior as running `cswap codex auto` in a terminal.)"""


class CodexAuto(Vertical):
    """Hidden, with no engine, until Codex accounts are listed."""

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.display = False
        self.engine: CodexAutoSwitch | None = None
        self._live = False  # whether an engine starts live without asking

    def compose(self) -> ComposeResult:
        with Horizontal(id="codex-title-row"):
            yield Static(id="codex-badge")
            yield Static("Codex auto-switch · same thresholds, only while Codex is idle", id="codex-summary")
        yield Static(id="codex-candidates")

    def begin(self, *, live: bool = False) -> None:
        """Called by the screen once its settings are loaded, which is after this is mounted.
        ``live``: asked for on the command line, so go live once accounts are listed."""
        self._live = live
        self.watch(self.app, "codex_view", self.show_view)
        self.watch(self.app, "theme", lambda _: self.show_view(self.app.codex_view))

    def on_unmount(self) -> None:
        self._stop()

    def show_view(self, view: dict | None) -> None:
        rows = (view or {}).get("accounts", [])
        if view and view.get("error") and self.engine:
            return  # a failed refresh doesn't mean that the accounts are gone
        self.display = bool(rows)
        if not rows:
            self._stop()
            return
        if not self.engine:
            self._start(dry_run=not self._live)
        # What the engine could pick, judged on the usage it accepts, and what needs a new sign-in.
        shown = [row for row in rows
                 if row["active"] or signed_out(row) and not row["disabled"] or not unusable(row)]
        accounts = tuple(replace(acc, usage=replace(acc.usage, last_good=limits(row)))
                         for row, acc in ((row, card(row)) for row in shown))
        active = next((acc.number for acc in accounts if acc.is_active), None)
        self.query_one("#codex-candidates", Static).update(self.screen._candidates_text(
            AccountsSnapshot(active, accounts, taken_at=0), active, codex=True))

    def toggle(self) -> None:
        if not self.engine:
            return
        if self.engine.dry_run:
            self.app.push_screen(ConfirmModal(_LIVE, title="Go live with Codex", yes_label="Go live"),
                                 lambda confirmed: self._start(dry_run=False) if confirmed else None)
        else:
            self._live = False
            self._start(dry_run=True)

    def _start(self, *, dry_run: bool) -> None:
        if not self.is_attached:
            return
        self._stop()
        screen = self.screen
        self.engine = CodexAutoSwitch(screen._settings, self._emit_from_thread, dry_run=dry_run)
        # On the screen, like Claude's.
        screen.run_worker(self.engine.run, thread=True, group="engine", exit_on_error=False)
        badge = self.query_one("#codex-badge", Static)
        badge.update(" DRY-RUN " if dry_run else " LIVE ")
        badge.set_classes("dry" if dry_run else "live")
        screen._log_start(dry_run, "Codex ")

    def _stop(self) -> None:
        if self.engine:
            self.engine.stop()
            self.engine = None

    def _emit_from_thread(self, event: AutoSwitchEvent) -> None:
        try:
            self.app.call_from_thread(self._on_event, event)
        except Exception:
            pass  # the screen or the app closed during the check

    def _on_event(self, event: AutoSwitchEvent) -> None:
        if not self.is_attached:
            return
        self.screen._log_event(event, "Codex: ")
        if event.kind in ("switch", "waiting", "notice"):
            self.app.request_refresh()


_PROXY_ON = """Let the proxy switch by itself? When the ChatGPT account it uses is at \
its limit, signed out or disabled, it moves on to another one.

This is a setting on the proxy. It is for everyone who uses the proxy, and stays \
on when you leave this page or close cswap, until it is turned off."""


class ProxyAuto(Vertical):
    """Hidden without a proxy."""

    def compose(self) -> ComposeResult:
        with Horizontal(id="proxy-title-row"):
            yield Static(id="proxy-badge")
            yield Static("Proxy auto-switch · a setting on the proxy, stays when you leave", id="proxy-summary")
        yield Static(id="proxy-text", markup=False)

    def on_mount(self) -> None:
        self.watch(self.app, "codex_view", self._show)

    def _show(self, view: dict | None) -> None:
        self.display = self.app.proxy_set_up
        if not self.display:
            return
        on = view["proxy"]["auto"]
        badge = self.query_one("#proxy-badge", Static)
        badge.update({True: " ON ", False: " OFF ", None: " ? "}[on])
        badge.set_classes("live" if on else "dry")
        text = self.query_one("#proxy-text", Static)
        text.update(note := self._problem(view) or view["proxyAuto"])
        text.display = bool(note)

    @staticmethod
    def _problem(view: dict) -> str:
        """Why the setting can't be shown or changed now."""
        if view["proxy"]["state"] != "ok":
            return view["proxyNote"]
        return proxy.TOO_OLD if view["proxy"]["auto"] is None else ""

    def toggle(self) -> None:
        view = self.app.codex_view
        if problem := self._problem(view):
            self.app.notify(problem, severity="warning")
        elif view["proxy"]["auto"]:
            self.app.do_set_proxy_auto(False)
        else:
            self.app.push_screen(
                ConfirmModal(_PROXY_ON, title="Automatic switching on the proxy", yes_label="Turn on"),
                lambda confirmed: self.app.do_set_proxy_auto(True) if confirmed else None)
