"""Provider-specific CLI. Never reinterpret arguments passed through to a child."""

from __future__ import annotations

import argparse
import getpass
import json
import signal
import subprocess
import sys
import time
import warnings

from claude_swap import paths
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.printer import accent, bolded, codex_accent, dimmed, muted, yellowed
from claude_swap.settings import AUTOSWITCH_STRATEGIES, load_settings, merged_with_cli

from . import CodexError, daemon, proxy
from .choose import STRATEGIES, choose
from .store import Store, needs_sign_in
from .views import (
    ACCOUNT_KEYS, REUSE_S, account_info, bar_blocks, moves_on_note, proxy_auto_help, proxy_name,
    proxy_text, snapshot, text,
)


def select_provider(argv: list[str]) -> tuple[str | None, list[str]]:
    if not argv:
        return None, argv
    if argv[0] in {"claude", "codex"}:
        return argv[0], argv[1:]
    if argv[0] not in {"list", "ls", "status", "switch", "remove", "rm", "alias", "enable", "disable"}:
        return None, argv
    for i, arg in enumerate(argv[1:], 1):
        if arg == "--":
            break
        if arg == "--provider" or arg.startswith("--provider="):
            end = i + (2 if arg == "--provider" else 1)
            if "=" in arg:
                provider = arg.partition("=")[2]
            else:
                provider = argv[i + 1] if end <= len(argv) else ""
            if provider not in {"claude", "codex"}:
                raise SystemExit("--provider must be claude or codex")
            return provider, argv[:i] + argv[end:]
    return None, argv


def list_aliases() -> None:
    print(bolded("Codex aliases:"))
    store = Store()
    try:
        with store.locked():
            rows = [(a.number, a.alias, a.email or ("ChatGPT" if a.workspace else "API key"))
                    for a in store.accounts if a.alias]
        if not rows:
            print(dimmed("No aliases set"))
        for number, alias, email in rows:
            print(f"  {number}: {alias} {muted(f'({email})')}")
    except (ClaudeSwitchError, OSError):
        print("Cannot read Codex aliases.", file=sys.stderr)


def _parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"{prog} codex", description="Manage Codex CLI accounts")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="save the current Codex login")
    add.add_argument("--alias", default="")
    login = commands.add_parser("login", help="sign in separately, or replace an inactive login")
    login.add_argument("account", nargs="?")
    login.add_argument("--alias", default="")
    methods = login.add_mutually_exclusive_group()
    methods.add_argument("--device-auth", action="store_const", const="--device-auth", dest="method")
    methods.add_argument("--with-api-key", action="store_const", const="--with-api-key", dest="method",
                         help="read the API key from stdin or a hidden prompt")
    for name, help_text in (("list", "show accounts and usage"), ("status", "show the active login"),
                            ("switch", "switch by slot, email or alias; omit to rotate")):
        command = commands.add_parser(name, help=help_text, aliases=["ls"] if name == "list" else [])
        if name == "switch":
            command.add_argument("account", nargs="?")
            command.add_argument(
                "--strategy", choices=STRATEGIES,
                help="best: the account with the most quota left; next-available: "
                     "rotate, skipping accounts at a limit",
            )
            command.add_argument(
                "--restart-daemon", action="store_true",
                help="restart a running Codex server (may interrupt active sessions)",
            )
        command.add_argument("--json", action="store_true")
        if name == "list":
            command.add_argument("--usable-first", action="store_true",
                                 help="accounts usable now first, then those at a limit, soonest usable first")
            command.add_argument("--token-status", action="store_true", help="show each login's token state")
    alias = commands.add_parser("alias", aliases=["rename"], help="set or clear a short name")
    alias.add_argument("account", nargs="?")
    alias.add_argument("name", nargs="?")
    alias.add_argument("--unset", action="store_true")
    for name, value, help_text in (
        ("threshold", "PCT", "set the usage at which auto-switch leaves one account; omit to list"),
        ("priority", "TIER", "rank an account for the priority-consume-first strategy; omit to list"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("account", nargs="?")
        command.add_argument("value", nargs="?", metavar=value)
        command.add_argument("--unset", action="store_true", help="go back to the default")
    remove = commands.add_parser("remove", aliases=["rm"], help="forget an inactive login")
    remove.add_argument("account")
    remove.add_argument("-y", "--yes", action="store_true")
    for name, help_text in (("disable", "skip in rotation"), ("enable", "include in rotation")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("account")
    auto = commands.add_parser("auto", help="switch when the login in use nears a limit, once Codex is idle")
    auto.add_argument("--ping-only", action="store_true", help="run only codex.autoPing, without switching")
    auto.add_argument("--once", action="store_true",
                      help="check once and exit: 0 switched, 1 error, 2 nothing to do, 3 blocked or waiting")
    auto.add_argument("--json", action="store_true", help="one JSON event per line")
    auto.add_argument("--dry-run", action="store_true", help="report, but never switch")
    auto.add_argument("--strategy", choices=AUTOSWITCH_STRATEGIES, help="which account to use; see `cswap auto --help`")
    auto.add_argument("--threshold", type=float, metavar="PCT", help="switch line for the 5h window, or for all")
    auto.add_argument("--weekly-threshold", type=float, metavar="PCT", help="separate switch line for the weekly windows")
    auto.add_argument("--interval", type=float, metavar="SECONDS", help="time between checks")
    auto.add_argument("--cooldown", type=float, metavar="SECONDS", help="minimum time between switches")
    remote = commands.add_parser("proxy", help="show or switch the account a CLIProxyAPI proxy uses")
    remote.add_argument("account", nargs="?", help="switch the proxy to this slot, email or alias")
    remote.add_argument("--setup", metavar="ADDRESS",
                        help="save the proxy's address and key; reads the key from stdin or a hidden prompt")
    remote.add_argument("--off", action="store_true", help="forget the proxy's address and key")
    remote.add_argument("--auto", choices=("on", "off"),
                        help="let the proxy switch by itself when its account hits a limit; saved on the proxy")
    ping = commands.add_parser("ping", help="send one minimal request without switching (consumes usage)")
    target = ping.add_mutually_exclusive_group(required=True)
    target.add_argument("account", nargs="?", help="Codex slot or alias")
    target.add_argument("--status", action="store_true", help="show the worker and last ping per account")
    target.add_argument("--history", nargs="?", const="", metavar="ACCOUNT",
                        help="recent ping events, optionally for a slot or alias")
    ping.add_argument("--limit", type=int, help="number of events to show with --history (default 20)")
    run = commands.add_parser("run", help="run an inactive login in an isolated Codex home")
    run.add_argument("account")
    run.add_argument("args", nargs=argparse.REMAINDER)
    return parser


def _list_policies(store: Store, name: str) -> None:
    """The thresholds that are set, or every account's priority, as Claude's commands list them."""
    with store.locked():
        accounts = sorted(store.accounts, key=lambda a: a.number)
    if name == "priority":
        print(bolded("Account priorities (higher first; default 0):"))
        for a in accounts:
            print(f"  Codex Account-{a.number}  {a.label}  {a.priority}")
        print(dimmed("Used only by the strategy priority-consume-first"))
        return
    print(bolded("Switch-away thresholds:"))
    print(f"  {dimmed('global default')}  {load_settings(paths.get_backup_root()).threshold:g}%")
    rows = [a for a in accounts if a.threshold is not None]
    for a in rows:
        print(f"  Codex Account-{a.number}  {a.label}  {a.threshold:g}%")
    if not rows:
        print(dimmed("  No per-account overrides set"))


def show_event(event, as_json: bool) -> None:
    """Print an auto-switch event. The names say Codex, as `cswap auto` can print Claude's too."""
    if as_json:
        print(json.dumps(event.to_json() | {"event": f"codex-{event.kind}"}), flush=True)
        return
    style = {"switch": accent, "error": yellowed, "waiting": yellowed, "notice": yellowed}.get(event.kind, dimmed)
    print(f"{time.strftime('%H:%M:%S')}  {style(f'Codex: {event.human()}')}", flush=True)


def _auto(args: argparse.Namespace) -> None:
    from .auto import CodexAutoSwitch

    from .ping import AutoPing, settings, MODEL_REQUIRED

    ping = AutoPing(lambda event: show_event(event, args.json), args.dry_run)
    if args.ping_only:
        cfg = settings()
        if not cfg.auto_ping:
            raise CodexError("First run: cswap config set codex.autoPing true")
        if not cfg.ping_model:
            raise CodexError(MODEL_REQUIRED)
        if args.once:
            sys.exit(ping.tick().value)
        signal.signal(signal.SIGTERM, lambda *_: ping.stop.set())
        ping.run()
        return
    engine = CodexAutoSwitch(merged_with_cli(load_settings(paths.get_backup_root()), args),
                             lambda event: show_event(event, args.json), dry_run=args.dry_run)
    if args.once:
        ping.tick()
        sys.exit(engine.tick().value)
    signal.signal(signal.SIGTERM, lambda *_: engine.stop())
    if not args.json:
        print(dimmed("Codex auto-switch running. It switches only while Codex is idle. Ctrl-C to stop"))
    with ping.alongside():
        engine.run()


def _pick(strategy: str, as_json: bool) -> tuple[dict | None, dict]:
    """The account ``strategy`` picks and what to add to the JSON result. With
    no account to switch to, says why."""
    view = snapshot(internal=True, ask_proxy=False)
    if view.get("error"):
        raise CodexError(view["error"])
    choice = choose(view["accounts"], strategy)
    result = {"switched": choice.target is not None, "strategy": strategy,
              "warnings": [f"Skipped {skipped}" for skipped in choice.skipped]}
    if not as_json:
        for skipped in choice.skipped:
            print(f"{accent('Skipping')} {skipped}")
        if not choice.target:
            print(choice.message)
    elif not choice.target:
        current = next((row for row in view["accounts"] if row["active"]), None)
        to = current and {key: current[key] for key in ACCOUNT_KEYS}
        print(json.dumps({"schemaVersion": 1, "provider": "codex", "to": to, **result,
                          "reason": choice.reason, "message": choice.message}, indent=2))
    return choice.target, result


def _find_on_proxy(store: Store, there: proxy.Accounts, name: str) -> proxy.ProxyAccount:
    """The proxy's login for the account a person named. An email can also name
    an account that only the proxy has."""
    with store.locked():
        local = any(a.email.casefold() == name.casefold() for a in store.accounts)
        if not local and "@" in name:
            named = [a for a in there.accounts if a.email.casefold() == name.casefold()]
            if len(named) == 1:
                return named[0]
            if named:
                raise CodexError("Multiple proxy accounts match. Choose one on the switch page.")
        account = store.resolve(name)
    return proxy.login_for(there, account_info(account))


def _proxy(store: Store, args: argparse.Namespace) -> None:
    if args.off:
        print("The proxy is forgotten." if proxy.forget(store.root) else "No proxy was set up.")
        return
    if args.setup is not None:
        # Never fall back to an echoed prompt if the terminal can't hide input.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                key = getpass.getpass("Proxy key: ") if sys.stdin.isatty() else sys.stdin.read()
            except getpass.GetPassWarning:
                raise CodexError("Cannot hide the key on this terminal. Supply it on stdin.") from None
        found = proxy.Proxy.at(args.setup.strip(), key.strip())
        there = found.accounts()
        with store.locked():
            proxy.save(store.root, found)
        print(f"{accent('Saved')} the proxy and its key.\n")
    else:
        found = proxy.load(store.root)
        if not found:
            raise CodexError(proxy.NOT_SET_UP)
        if args.account:
            there, switched = found.use(lambda there: _find_on_proxy(store, there, args.account))
            label = "The proxy now uses" if switched else "The proxy already uses"
            print(f"{accent(label)} {proxy_name(store, there.current)}")
            if note := moves_on_note(there):
                print(yellowed(note))
            return
        if args.auto:
            on = args.auto == "on"
            there, changed = found.set_auto(on)
            print(f"{accent('Automatic switching on the proxy is ' + ('now' if changed else 'already'))} {args.auto}")
            print(dimmed(proxy_auto_help(there)))
            return
        there = found.accounts()
    print(proxy_text(store, there))


@codex_accent()
def main(argv: list[str], prog: str) -> None:
    parser = _parser(prog)
    args = parser.parse_args(argv)
    verb = args.command
    as_json = getattr(args, "json", False)
    store = Store()
    try:
        if verb in ("list", "ls", "status"):
            status = verb == "status"
            usable_first = not status and args.usable_first
            token_status = not status and args.token_status
            if token_status and as_json:
                parser.error("--token-status cannot be combined with --json")
            view = snapshot(status=status, internal=not as_json, usable_first=usable_first)
            print(json.dumps(view, indent=2) if as_json else text(
                view, status=status, usable_first=usable_first, token_status=token_status))
            if view.get("error"):
                sys.exit(1)
            return
        if verb == "auto":
            _auto(args)
            return
        if getattr(args, "account", None) == "":
            parser.error("account must not be empty")
        if verb == "proxy":
            if (args.setup is not None) + args.off + bool(args.account) + bool(args.auto) > 1:
                parser.error("choose an account, --setup, --auto or --off")
            _proxy(store, args)
            return
        if verb == "ping":
            from .ping import manual

            from .ping_history import render

            if args.limit is not None and (args.history is None or args.limit < 1):
                parser.error("--limit needs --history and a positive number")
            if args.status:
                from ..background import show_status
                show_status(paths.get_backup_root())
                print(render(store, summary=True))
            elif args.history is not None:
                print(render(store, target=args.history, limit=args.limit or 20))
            else:
                print(manual(store, args.account))
            return
        if verb == "run":
            sys.exit(store.run(args.account, args.args))
        if verb == "add":
            account = store.add(args.alias)
        elif verb == "login":
            key = None
            if args.method == "--with-api-key":
                key = getpass.getpass("API key: ") if sys.stdin.isatty() else sys.stdin.read().strip()
                if not key:
                    raise CodexError("Missing API key.")
            account = store.login(args.account, args.alias, args.method, key)
        elif verb == "switch":
            picked = {}  # what the choice adds to the JSON result
            if args.strategy:
                if args.account:
                    parser.error("--strategy cannot be combined with an account")
                target, picked = _pick(args.strategy, as_json)
                if not target:
                    return
                account = store.switch(target["number"], expected=target["uid"])
            else:
                account = store.switch(args.account)
                skipped = [needs_sign_in(a.number) for a in store.skipped]
                picked = {"warnings": [f"Skipped {name}" for name in skipped]} if skipped else {}
                if not as_json:
                    for name in skipped:
                        print(f"{accent('Skipping')} {name}")
            if not store.switched and not as_json:
                print(f"{accent('Already on')} Codex Account-{account.number} ({account.label})")
            running = daemon.running()
            restart = running and args.restart_daemon
            stale = running and (store.switched or daemon.may_be_stale())
            if stale and not restart and not as_json and sys.stdin.isatty() and sys.stdout.isatty():
                if store.switched:
                    print(f"Selected Codex login on disk: {account.label}")
                try:
                    restart = input(f"{daemon.PROMPT} [y/N] ").strip().lower() in ("y", "yes")
                except EOFError:
                    restart = False
            if restart:
                daemon.restart(account.uid)
            if as_json:
                result = {"schemaVersion": 1, "provider": "codex", "to": account_info(account), **picked}
                if running:
                    result["daemonRestarted"] = restart
                    if stale and not restart:
                        result["warning"] = daemon.NOTE
                print(json.dumps(result, indent=2))
                return
            if store.switched:
                label = "Selected on disk:" if stale and not restart else "Switched to"
                print(f"{accent(label)} Codex Account-{account.number} ({account.label})")
                try:
                    print(text(snapshot(internal=True, reuse_s=REUSE_S if args.strategy else 0)))
                except Exception:
                    # The switch has committed. Never report a failed repaint as a failed switch.
                    print(dimmed("  (usage display unavailable — run `cswap codex list` to retry)"))
            if stale and not restart:
                print("\nUse `codex --no-daemon` or, after saving work, `codex app-server daemon restart`.")
            elif store.switched or restart:
                print(dimmed("\nStart a new Codex session and check /status."))
            return
        elif verb in ("alias", "rename"):
            if not args.account and not args.unset:
                list_aliases()
                return
            if not args.account or bool(args.name) == args.unset:
                parser.error("specify a name or --unset")
            account = store.edit(args.account, "alias", args.name or "")
        elif verb in ("threshold", "priority"):
            if not args.account and not args.unset:
                _list_policies(store, verb)
                return
            if not args.account or bool(args.value) == args.unset:
                parser.error("specify a value or --unset")
            account = store.edit(args.account, verb, args.value)
        elif verb in ("remove", "rm"):
            with store.locked():
                selected = store.resolve(args.account)
            if not args.yes and input(f"Remove Codex login {selected.label}? [y/N] ").lower() not in ("y", "yes"):
                return
            account = store.edit(args.account, "remove", expected=selected.uid)
            print(f"{accent('Removed')} Codex Account-{account.number} ({account.label}). Profile history was not deleted.")
            return
        else:
            account = store.edit(args.account, verb)
        print(f"{accent('Saved')} Codex Account-{account.number} ({account.label})")
    except (ClaudeSwitchError, OSError, EOFError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, ClaudeSwitchError) else "Check the Codex installation, input and file permissions."
        if as_json:
            print(json.dumps({"schemaVersion": 1, "error": message}))
        else:
            print(f"Codex: {message}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
