"""Dashboard: static account overview on top, a nested action menu below.

The accounts panel is the monitor (active account full-size, others as
one-line minis); the arrow keys drive the *menu*, not the accounts. Anything
account-targeted opens a context of its own:

- ``s`` / menu "Switch account" → :class:`SwitchScreen` — every account
  full-size, Enter switches, pops back. Unavailable while there is no other
  account to switch to.
- ``w`` / menu "Watch accounts" / ``cswap watch`` → :class:`WatchScreen` —
  the same full cards but read-only: a live monitor. ``s`` arms selection
  (cursor appears on the first account to switch to), Enter switches and
  *stays watching*, Esc disarms.
- "Add", "Disable / enable" and "Remove account" nest into submenus, with a
  heading per service when they cover Codex too.

No global command palette: actions live where their context is.
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import TYPE_CHECKING, Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, ListItem, ListView, Static

from claude_swap.codex import views as codex_views
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.tui.widgets import (
    AccountItem,
    AccountsPanel,
    CodexItem,
    MenuItem,
    ProxyItem,
    ServiceHeading,
)

if TYPE_CHECKING:
    from claude_swap.tui.app import CswapApp

FLASH_S = 1.5  # how long a just-refreshed row stays highlighted

MenuEntries = list[tuple[str, str]]  # (label, action_id)

_BACK = ("← back", "back")


def _show_heading(event: ListView.Highlighted) -> None:
    """Scroll a service's heading into view along with its first entry."""
    index = event.list_view.index
    if index and isinstance(event.list_view.children[index - 1], ServiceHeading):
        event.list_view.children[index - 1].scroll_visible(animate=False)


def _in_use(others_usable: list[bool]) -> str:
    """Why the account in use can't be removed. ``others_usable``: for each other
    account, whether a switch to it would work. A disabled one counts."""
    if not others_usable:
        return "in use, and the only account"
    if not any(others_usable):
        return "in use, and no other account is signed in"
    return "in use, switch to another first"


class DashboardScreen(Screen):
    BINDINGS = [
        Binding("s", "open_switch", "Switch accounts"),
        Binding("w", "app.open_watch", "Watch"),
        Binding("escape,left", "menu_back", "Back", show=False),
        Binding("q", "app.quit", "Quit"),
        # Power shortcuts; the menu is the discoverable path.
        Binding("g", "app.open_auto", "Auto view", show=False),
        Binding("f", "app.refresh_full", "Refresh usage", show=False),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    app: "CswapApp"

    def __init__(self) -> None:
        super().__init__()
        # Stack of (title, what lists its entries); depth 1 = root menu.
        self._menu_stack: list[tuple[str, Callable[[], MenuEntries]]] = []
        self._menu_lock = asyncio.Lock()
        # The accounts the drawn menu names, by number: what its rows act on.
        self._listed: dict[str, AccountSnapshot] = {}

    def compose(self) -> ComposeResult:
        yield AccountsPanel(id="accounts-panel")
        yield Static("", id="menu-title")
        yield ListView(id="menu")
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#menu", ListView).focus()
        await self._push_menu("menu", self._root_entries)
        self.watch(self.app, "snapshot", self._update_menu)
        self.watch(self.app, "switch_targets", self._update_menu)
        self.watch(self.app, "codex_view", self._update_menu)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # Allowed while the accounts load, so nothing flickers for most people.
        return action != "open_switch" or self.app.switch_targets != frozenset()

    async def _update_menu(self) -> None:
        """Fit the menu to the accounts loaded so far, adding any it lacks."""
        async with self._menu_lock:
            menu = self.query_one("#menu", ListView)
            drawn = {"heading", *(item.action_id for item in menu.query(MenuItem))}
            _title, entries = self._menu_stack[-1]
            if any(action_id not in drawn for _, action_id in entries()):
                await self._draw_menu(keep=menu.highlighted_child)
            else:
                self._fit_entries()

    def _fit_entries(self) -> None:
        menu = self.query_one("#menu", ListView)
        for item in menu.query(MenuItem):
            claude_only = item.action_id == "auto" and self.app.codex_listed
            item.show("Claude auto-switch view" if claude_only else item.label,
                      self._blocked(item.action_id))
        if menu.highlighted_child is None or menu.highlighted_child.disabled:
            menu.action_cursor_down()

    def _blocked(self, action_id: str) -> str | None:
        """Why an entry can't be chosen now, if it can't."""
        rows = (self.app.codex_view or {}).get("accounts", [])
        if action_id == "switch" and self.app.switch_targets == frozenset():
            return "no other account"
        if action_id == "add-codex-login" and any(row["active"] for row in rows):
            return "already saved"
        if action_id.startswith("remove:codex:"):
            row = self.app.codex_row(action_id.removeprefix("remove:codex:"))
            if row is None:
                return "no longer listed"
            if row["active"]:
                return _in_use([not codex_views.signed_out(other)
                                for other in rows if other is not row])
            if row["running"]:
                return "open in `cswap codex run`, close it first"
        elif action_id.startswith("remove:"):
            accounts = self.app.snapshot.accounts if self.app.snapshot else ()
            acc = next((a for a in accounts if f"remove:{a.number}" == action_id), None)
            if acc is None:
                return "no longer listed"
            if acc.is_active:
                return _in_use([
                    other.switchable and other.usage.sentinel != USAGE_RELOGIN_REQUIRED
                    for other in accounts if other is not acc
                ])
            if self.app.switcher.live_session_pids_for(acc.number, acc.email):
                return "open in `cswap run`, close it first"
        return None

    # -- menu plumbing --------------------------------------------------------

    def _root_entries(self) -> MenuEntries:
        # No "Refresh" entry: every view auto-refreshes, so a menu item would
        # wrongly imply the user has to. `f` stays as a hidden escape hatch.
        return [
            ("Switch account…", "switch"),
            ("Watch accounts", "watch"),
            ("Auto-switch view", "auto"),
            ("Add account…", "add-menu"),
            ("Disable / enable account…", "disable-menu"),
            ("Remove account…", "remove-menu"),
            ("Theme…", "theme-menu"),
            ("Quit", "quit"),
        ]

    def _by_service(self, claude: MenuEntries, codex: MenuEntries) -> MenuEntries:
        """All entries and a way back, under a heading per service if any are for Codex."""
        if codex:
            claude = [("Claude Code", "heading"), *claude] if claude else []
            codex = [("Codex", "heading"), *codex]
        return [*claude, *codex, _BACK]

    def _add_entries(self) -> MenuEntries:
        snap = self.app.snapshot
        saved = "  (already saved, refreshes the copy)" if snap and snap.active_number else ""
        return self._by_service(
            [
                ("Sign in to another account…", "add-signin"),
                (f"From current Claude Code login{saved}", "add-login"),
                ("From a setup-token / API key…", "add-token"),
            ],
            [
                ("Sign in to another account…", "add-codex-signin"),
                ("Sign in with a device code…", "add-codex-device"),
                ("From current Codex login", "add-codex-login"),
            ] if self.app.codex_offered else [],
        )

    def _account_entries(
        self, action: str, label: Callable[[AccountSnapshot], str] = lambda acc: ""
    ) -> MenuEntries:
        """One row per account: its name, then ``label``."""

        def name(acc: AccountSnapshot, tag: bool) -> str:
            who = f"{acc.alias} ({acc.email})" if acc.alias else acc.email
            return f"{acc.number}  {who}" + (f"  [{acc.display_tag}]" if tag else "") + label(acc)

        snap = self.app.snapshot
        accounts = snap.accounts if snap else ()
        rows = (self.app.codex_view or {}).get("accounts", [])
        cards = [codex_views.card(row) for row in rows]
        return self._by_service(
            [(name(acc, self.app.tag_shown(acc)), f"{action}:{acc.number}")
             for acc in accounts],
            [(name(acc, self.app.codex_tag_shown(acc)), f"{action}:codex:{row['uid']}")
             for acc, row in zip(cards, rows)],
        )

    def _disable_entries(self) -> MenuEntries:
        """Each account's current state, and what selecting it does."""
        return self._account_entries("disable", lambda acc: (
            "  (disabled)   → enable" if acc.disabled else "   → disable"
        ))

    def _theme_entries(self) -> MenuEntries:
        """dark / light / auto, with the active setting marked."""
        current = self.app._theme_name
        entries: MenuEntries = [
            (f"{'●' if name == current else ' '} {name}", f"theme:{name}")
            for name in ("dark", "light", "auto")
        ]
        entries.append(_BACK)
        return entries

    async def _push_menu(self, title: str, entries: Callable[[], MenuEntries]) -> None:
        self._menu_stack.append((title, entries))
        await self._render_menu()

    async def _pop_menu(self) -> None:
        if len(self._menu_stack) > 1:
            self._menu_stack.pop()
            await self._render_menu()

    async def _render_menu(self) -> None:
        async with self._menu_lock:
            await self._draw_menu()

    async def _draw_menu(self, keep: MenuItem | None = None) -> None:
        """Draw the open menu. The cursor stays on ``keep``, or goes to the way
        back if that entry changed, so Enter never acts on another account."""
        entries = self._menu_stack[-1][1]()
        snap = self.app.snapshot
        self._listed = {acc.number: acc for acc in (snap.accounts if snap else ())}
        crumb = " › ".join(title for title, _ in self._menu_stack)
        self.query_one("#menu-title", Static).update(crumb)
        menu = self.query_one("#menu", ListView)
        await menu.clear()
        await menu.extend(
            ServiceHeading(label, classes="codex" if label == "Codex" else None)
            if action_id == "heading"
            else MenuItem(label, action_id, muted=(action_id == "back"))
            for label, action_id in entries
        )
        if keep is None:
            menu.index = 0
        else:
            kept = (keep.label, keep.action_id)
            menu.index = entries.index(kept) if kept in entries else len(entries) - 1
        self._fit_entries()

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        _show_heading(event)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        item = event.item
        if isinstance(item, MenuItem):
            await self._dispatch(item.action_id)

    async def _dispatch(self, action_id: str) -> None:
        app = self.app
        actions: dict[str, Callable[[], None]] = {
            "switch": self.action_open_switch,
            "watch": app.action_open_watch,
            "auto": app.action_open_auto,
            "add-signin": app.action_add_signin,
            "add-login": app.action_add_current,
            "add-token": app.action_add_token,
            "add-codex-signin": app.action_add_codex_signin,
            "add-codex-device": partial(app.action_add_codex_signin, "--device-auth"),
            "add-codex-login": app.action_add_codex_current,
            "quit": app.exit,
        }
        if action_id == "back":
            await self._pop_menu()
        elif action_id == "add-menu":
            await self._push_menu("add account", self._add_entries)
        elif action_id == "remove-menu":
            await self._push_menu("remove account", partial(self._account_entries, "remove"))
        elif action_id.startswith("remove:codex:"):
            app.confirm_remove_codex(action_id.removeprefix("remove:codex:"))
        elif action_id.startswith("remove:"):
            app.confirm_remove(self._listed[action_id.split(":", 1)[1]])
        elif action_id == "theme-menu":
            await self._push_menu("theme", self._theme_entries)
        elif action_id.startswith("theme:"):
            name = action_id.split(":", 1)[1]
            app.apply_theme(name)
            app.notify(f"Theme: {name}")
            await self._pop_menu()
        elif action_id == "disable-menu":
            await self._push_menu("disable / enable", self._disable_entries)
        elif action_id.startswith("disable:codex:"):
            app.do_toggle_disabled_codex(action_id.removeprefix("disable:codex:"))
            await self._pop_menu()
        elif action_id.startswith("disable:"):
            app.do_toggle_disabled(self._listed[action_id.split(":", 1)[1]])
            await self._pop_menu()
        else:
            actions[action_id]()

    # -- actions ----------------------------------------------------------------

    def action_open_switch(self) -> None:
        if not isinstance(self.app.screen, SwitchScreen):
            self.app.push_screen(SwitchScreen())

    async def action_menu_back(self) -> None:
        await self._pop_menu()

    def action_cursor_down(self) -> None:
        self.query_one("#menu", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#menu", ListView).action_cursor_up()


class AccountListScreen(Screen):
    """Shared machinery: a live ListView of full account cards.

    Subclasses decide what the cursor does — :class:`SwitchScreen` is
    selection-first, :class:`WatchScreen` is a monitor that can arm
    selection on demand.
    """

    app: "CswapApp"

    def __init__(self) -> None:
        super().__init__()
        self._render_lock = asyncio.Lock()
        self._numbers: list[str] = []
        self._stamps: dict[str, float | None] = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="list-title")
        yield ListView(id="accounts")
        note = Static(id="codex-note", markup=False)
        note.display = False
        yield note
        yield Footer()

    def on_mount(self) -> None:
        self.watch(self.app, "snapshot", self._on_snapshot)
        self.watch(self.app, "codex_view", self._on_snapshot)

    async def _on_snapshot(self, _value) -> None:
        async with self._render_lock:
            await self._render_accounts()

    async def _render_accounts(self) -> None:
        snap = self.app.snapshot or AccountsSnapshot(None, (), 0)
        view = self.app.codex_view or {}
        rows = view.get("accounts", [])
        note = self.query_one("#codex-note", Static)
        notice = view.get("notice") or {}
        only = view.get("proxyOnly", [])
        message = (view.get("error") or view.get("warning") or notice.get("text")
                   or view.get("proxyNote"))
        note.display = bool(message)
        if message:
            note.update(f"Codex: {message}")
        listview = self.query_one("#accounts", ListView)
        entries = [(acc.number, partial(AccountItem, acc)) for acc in snap.accounts]
        if rows or only:
            # A heading is a list row too: its "" keeps _numbers in step with the list.
            if entries:
                entries.insert(0, ("", partial(ServiceHeading, "Claude Code")))
            entries.append(("", partial(ServiceHeading, "Codex", classes="codex")))
            entries += [("codex:" + row["uid"], partial(CodexItem, row)) for row in rows]
            entries += [("proxy:" + acc["id"], partial(ProxyItem, acc)) for acc in only]
        numbers = [key for key, _ in entries]
        if numbers != self._numbers:
            previous = listview.index
            if previous is not None and previous < len(self._numbers):
                key = self._numbers[previous]
                previous = numbers.index(key) if key in numbers else None
            await listview.clear()
            await listview.extend(make() for _, make in entries)
            self._numbers = numbers
            listview.index = self._index_after_build(previous) if numbers else None
        else:
            for item, acc in zip(listview.query(AccountItem), snap.accounts):
                item.set_account(acc)
            for item, row in zip(listview.query(CodexItem), rows):
                item.set_row(row)
            for item, acc in zip(listview.query(ProxyItem), only):
                item.set_account(acc)
        self._flash_updated(snap, listview)

    def _choose(self, item: ListItem | None) -> bool:
        """Switch this computer to the row's account, or say why it can't.
        True if there is nothing left to choose."""
        if self.app.busy:
            self.app.notify("Another action is still running", severity="warning")
            return False
        if isinstance(item, CodexItem):
            self.app.do_switch_codex(item.number, item.uid)
        elif isinstance(item, AccountItem):
            self.app.do_switch(item.acc)
        else:
            if isinstance(item, ProxyItem):
                self.app.notify(
                    f"{item.account['email']} has no login on this computer. "
                    "Add one: cswap codex login", title="Only on the proxy", severity="warning")
            return False
        return not item.active

    def action_use_on_proxy(self) -> None:
        """Switch the Codex proxy to the row's account. The page stays open."""
        item = self.query_one("#accounts", ListView).highlighted_child
        if isinstance(item, CodexItem):
            self.app.do_switch_proxy(row=self.app.codex_row(item.uid))
        elif isinstance(item, ProxyItem):
            self.app.do_switch_proxy(only=item.account)

    def _index_after_build(self, previous: int | None) -> int | None:
        """Where the cursor lands after the list is (re)built. One left on an
        account in use moves on: the other service may have loaded later."""
        targets = self.app.switch_targets or ()
        if previous is not None and self._numbers[previous] in targets:
            return previous
        return self._start_index()

    def _start_index(self) -> int:
        """The first account a switch could move to, or else the first account."""
        targets = self.app.switch_targets or ()
        accounts = [i for i, key in enumerate(self._numbers) if key]
        return next((i for i in accounts if self._numbers[i] in targets), accounts[0])

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        _show_heading(event)
        self.refresh_bindings()  # the proxy key comes and goes with the row

    def _proxy_can_use(self) -> bool:
        """Whether the highlighted row is one to switch the Codex proxy to."""
        item = self.query_one("#accounts", ListView).highlighted_child
        return self.app.proxy_set_up and isinstance(item, (CodexItem, ProxyItem))

    def _flash_updated(self, snap: AccountsSnapshot, listview: ListView) -> None:
        """Briefly highlight rows whose stored measurement just advanced."""
        new_stamps = {acc.number: acc.usage.fetched_at for acc in snap.accounts}
        for row in (self.app.codex_view or {}).get("accounts", []):
            if row["usage"]["state"] == "ok":
                new_stamps["codex:" + row["uid"]] = row["entry"].fetched_at
        if self._stamps:
            changed = {
                num
                for num, ts in new_stamps.items()
                if ts is not None and ts != self._stamps.get(num)
            }
            for item, key in zip(listview.children, self._numbers):
                if key in changed and not item.has_class("flash"):
                    item.add_class("flash")
                    self.set_timer(FLASH_S, partial(item.remove_class, "flash"))
        self._stamps = new_stamps

    def action_cursor_down(self) -> None:
        self.query_one("#accounts", ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#accounts", ListView).action_cursor_up()


class SwitchScreen(AccountListScreen):
    """All accounts, full-size and alive: arrows pick, Enter switches."""

    BINDINGS = [
        # priority: outranks the focused ListView's own (hidden) enter binding
        # so "Switch" is visible in the footer; the action delegates right back
        # to the list cursor, so behavior is identical.
        Binding("enter", "select_highlighted", "Switch", priority=True),
        Binding("p", "use_on_proxy", "Switch proxy"),
        # One key, two labels: check_action shows the one that fits.
        Binding("b", "best_pick(False)", "Best pick"),
        Binding("b", "best_pick(True)", "Best Claude pick"),
        Binding("escape,q,s", "back", "Back"),
        Binding("j", "cursor_down", show=False),
        Binding("k", "cursor_up", show=False),
    ]

    def on_mount(self) -> None:
        self.query_one("#list-title", Static).update("switch to which account?")
        self.query_one("#accounts", ListView).focus()
        super().on_mount()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "best_pick":  # Claude accounts only
            return parameters == (self.app.codex_listed,) and any(
                not key.startswith(("codex:", "proxy:")) for key in self.app.switch_targets or ()
            )
        return action != "use_on_proxy" or self._proxy_can_use()

    def action_best_pick(self, _codex_listed: bool) -> None:
        self.app.action_switch_best()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if self._choose(event.item):
            self.app.pop_screen()

    def action_select_highlighted(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if listview.display:
            listview.action_select_cursor()

    def action_back(self) -> None:
        self.app.pop_screen()


class WatchScreen(AccountListScreen):
    """Live monitor of every account, full detail, hands-off by default.

    ``s`` arms selection (cursor appears on the first account to switch to); Enter then
    switches and stays here — you keep watching on the new account. Esc
    disarms selection first, then leaves the screen.
    """

    _WATCH_TITLE = "watching all accounts"
    _SELECT_TITLE = "switch to which account? · enter confirm · esc cancel"

    BINDINGS = [
        Binding("s", "start_select", "Switch"),
        Binding("enter", "select_highlighted", "Confirm", priority=True),
        Binding("p", "use_on_proxy", "Switch proxy"),
        Binding("f", "app.refresh_full", "Refresh", show=False),
        Binding("escape,q", "back", "Back"),
        # priority: the focused ListView would move its cursor instead of scrolling.
        Binding("down,j", "nav_down", show=False, priority=True),
        Binding("up,k", "nav_up", show=False, priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._selecting = False

    def on_mount(self) -> None:
        self.watch(self.app, "refresh_status", self._on_refresh_status)
        self.query_one("#list-title", Static).update(self._title_text())
        super().on_mount()

    def _title_text(self) -> str:
        if self._selecting:
            return self._SELECT_TITLE
        status = self.app.refresh_status
        return f"{self._WATCH_TITLE} · {status}" if status else self._WATCH_TITLE

    def _on_refresh_status(self, status: str) -> None:
        if not self._selecting:
            self.query_one("#list-title", Static).update(self._title_text())

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "select_highlighted" and not self._selecting:
            return False  # hidden and inert until selection is armed
        if action == "use_on_proxy":
            return self._selecting and self._proxy_can_use()
        if action == "start_select":
            return not self._selecting and bool(self.app.switch_targets)
        return True

    def _index_after_build(self, previous: int | None) -> int | None:
        if not self._selecting:
            return None  # monitor mode: no cursor at all
        return super()._index_after_build(previous)

    def _set_selecting(self, on: bool) -> None:
        self._selecting = on
        listview = self.query_one("#accounts", ListView)
        title = self.query_one("#list-title", Static)
        if on:
            if self._numbers:
                listview.index = self._start_index()
            listview.focus()
            title.update(self._SELECT_TITLE)
        else:
            listview.index = None
            self.set_focus(None)
            title.update(self._title_text())
        self.refresh_bindings()

    def action_start_select(self) -> None:
        self._set_selecting(True)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if not self._selecting:
            event.list_view.index = None  # a click while just watching
            return
        if self._choose(event.item):
            self._set_selecting(False)  # stay here, keep watching

    def action_select_highlighted(self) -> None:
        if self._selecting:
            self.query_one("#accounts", ListView).action_select_cursor()

    def action_back(self) -> None:
        if self._selecting:
            self._set_selecting(False)
        else:
            self.app.pop_screen()

    def action_nav_down(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if self._selecting:
            listview.action_cursor_down()
        else:
            listview.scroll_down(animate=False)

    def action_nav_up(self) -> None:
        listview = self.query_one("#accounts", ListView)
        if self._selecting:
            listview.action_cursor_up()
        else:
            listview.scroll_up(animate=False)
