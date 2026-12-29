# Codex CLI accounts

Claudex-Swap adds Codex to `cswap`; the original `claude-swap` package does not have these commands. From a checkout, use `uv run cswap` in place of `cswap` below.

## First switch

If you already use Codex, **save your current login before you switch**. Use `cswap codex login` for the next account, not `codex logout` or another plain `codex login`. Those sign the current account out at OpenAI too, so a saved copy stops working as well, and you have to sign in to that account again.

```bash
cswap codex add --alias personal   # register the login used by plain codex
cswap codex login --alias work     # browser sign-in without disturbing personal
cswap list                         # Claude Code first, then Codex
cswap codex switch work            # close plain Codex sessions before switching
codex login status                 # check the login method in the live home
cswap status                       # check both active accounts and their usage
cswap codex switch personal
```

No live login yet? Skip `add`, use `cswap codex login --alias personal`, then `cswap codex switch personal`. A new `login` does not activate the account. `--device-auth` signs in with a code you enter on any device, for a machine without a browser. The dashboard's "Add account" offers both. `--with-api-key` reads a key from stdin or a hidden prompt. Do not put a key in the command line.

## If `/status` shows the previous login

`cswap` marks the active login **on disk**. Codex can reuse a shared app server that still has the previous login in memory, even after you quit the terminal UI. To check the disk login without disturbing existing sessions, run `codex --no-daemon` and use `/status` before sending a prompt.

After saving any active work, run `codex app-server daemon restart` to reload the login for normal launches. Interactive switches offer to restart a running server; declining leaves the selection on disk. Choosing the login already in use changes nothing, and offers a restart only if the server may still hold an older one. `cswap codex switch work --restart-daemon` opts in without a prompt. A restart gives running turns up to a minute to finish, then interrupts them, and stops commands left running in the background. Open terminals reconnect by themselves. List and status warn if the login file appears newer than the server socket; this is a hint, not a live account check.

## Choosing an account

Slots and aliases are local to each provider. Use a number, alias, or exact email. For two workspaces with the same email, choose the number or give each an alias. A bare `cswap switch` and all existing account-changing commands still act on Claude Code.

| Command | Effect |
|---|---|
| `cswap codex list --usable-first` | List accounts you can use now first, then those at a limit, soonest usable first. Works like Claude's option. |
| `cswap codex list --token-status` | Add the state of each ChatGPT login's token: fresh or expired, and until when. |
| `cswap codex switch` | Rotate to the next enabled Codex login. Like both strategies, it names and passes over an account that needs a new sign-in. |
| `cswap codex switch --strategy best` | Switch to the account with the most quota left. Stays put unless one is known to have more left than the current one. |
| `cswap codex switch --strategy next-available` | Rotate, skipping accounts at a limit. |
| `cswap switch --provider codex 2` | Same as `cswap codex switch 2`. An explicit target can be disabled. |
| `cswap codex disable 2` / `enable 2` | Skip or include that slot during manual rotation. |
| `cswap codex threshold 2 85` / `priority 2 100` | Set one account's [auto-switch](#auto-switching) line or tier. `--unset` clears it. Without an account, lists them. |
| `cswap codex alias 2 work` | Name or rename a login. Use `alias 2 --unset` to clear it. |
| `cswap codex login 2` | Sign in again to the same inactive account and workspace. |
| `cswap codex run work -- exec "Summarize the tests"` | Run an inactive login without changing the live login. |
| `cswap codex remove 2` | Forget an inactive login after confirmation. Does not revoke access or delete conversations. |

Both strategies count an account's main limits, not extra ones that cover a single model or feature. They skip accounts that are disabled, need a new sign-in or are open in `cswap codex run`. When they stay put, they say why and `--restart-daemon` does nothing.

`list`, `status`, `alias`, the dashboard and `watch` show Claude first and Codex second once Codex is configured. Use `cswap claude list` or `cswap codex list` for one service. Both prefixes work with `status`, `alias`, `add`, `login`, `switch`, `remove`, `enable`, `disable` and `run`. Scripts can still use `--provider claude` or `--provider codex` with `list`, `status`, `alias`, `switch`, `remove`, `enable` and `disable`.

Use `cswap claude tui` or `cswap claude watch` to skip Codex usage checks. In the dashboard or `watch` press `s`, choose a Codex row and press Enter. `s` is offered only when there is another account to switch to. The dashboard's add, disable / enable and remove menus list both services. There, Codex accounts are added by signing in, through a browser or with a device code, or from the current login; use `cswap codex login` for an API key or a new sign-in to a saved account. The account in use can't be removed, and neither can one open in `cswap codex run`. The menu bar, import/export, purge and directory mappings remain Claude-only.

## Auto-switching

Off by default. When the login in use reaches a switch line, cswap can move to another account, once Codex is idle. It changes this computer's account only. A proxy can [switch by itself](#automatic-switching-on-the-proxy).

```bash
cswap config set codex.autoSwitch true   # cswap auto then covers Codex accounts too
cswap codex auto                         # or run it for Codex only, whatever that setting says
cswap codex auto --dry-run               # report, but never switch
```

`cswap codex auto` also takes `--once` and `--json`, with the exit codes of `cswap auto`. In `cswap auto --once`, the exit code is always Claude's.

The dashboard's auto-switch page (`g`) covers both services. It starts in dry-run every time. `l` turns Claude's switching on and `o` turns Codex's on, each after a confirmation, and both stop when you leave the page.

- **When it switches, and where to.** By [Claude's rules](auto-switch.md), with the same `autoswitch` settings: strategy, both thresholds, cooldown, margin and interval. `--strategy`, `--threshold`, `--weekly-threshold`, `--cooldown` and `--interval` change them for one run. `consume-first` and `priority-consume-first` switch more often than the others, and each switch restarts Codex's server. Accounts that are disabled, need a new sign-in, use an API key or are open in `cswap codex run` are never picked. `autoswitch.model` and `includeApiKeyAccounts` don't apply to Codex.
- **Per account.** `cswap codex threshold 2 85` gives one account its own switch line, and `cswap codex priority 2 100` ranks it for `priority-consume-first`. They work like [Claude's](auto-switch.md#per-account-threshold), survive a new sign-in and go away with the account. cswap 0.3.0 and older can't read the Codex account list while either is set. Clear them with `--unset` before you go back to such a version.
- **If the usage of the login in use can't be read, it stays** and says why. Claude's engine moves on after a few failed checks. Here a switch can interrupt sessions, and a failed check doesn't mean that the quota is used up.
- **It waits for Codex.** Open sessions get the new login only when Codex's server restarts, which takes about 10 seconds and keeps conversations and drafts. A restart can cut off a reply and stops background commands. So cswap waits while a session is writing a reply or a command it started still runs in the background, and says which: ``Waiting to switch to work: `npm run dev` is still running in ~/app``. If no server is running, it just switches.
- **To switch at once** instead of waiting, press `n` in the dashboard, which shows the same message under the Codex heading, or run `cswap codex switch work --restart-daemon`. Both restart the server whatever is running.
- **If it can't tell, it doesn't switch.** The questions it asks Codex's server are internal to Codex (checked with 0.179.0) and can change.
- **A reply that fails on the limit doesn't resume by itself.** The switch follows, and then you send your message again.
- **Not covered:** sessions started with `codex --no-daemon` or in an IDE run a server of their own, which cswap doesn't check. A switch doesn't interrupt them, but they keep the old account until you restart them. Sessions of `cswap codex run` always keep theirs.

Run it in your normal terminal: the restarted server, and the commands Codex runs, get their environment from there.

## Auto Ping

Pings use real Codex quota. Choose a native model ID your plan supports that counts toward the desired limits (not a proxy alias). `config set` checks the exact, case-sensitive IDs listed by the native Codex picker (`codex debug models`). A typo prints the available IDs. If the catalog is unavailable, the previous setting stays in place. This check does not send a prompt or guarantee access on every saved account. There is no default model or automatic model substitution by cswap. Cost and eligibility depend on your plan; a successful command doesn't prove the clock started.

```sh
cswap config set codex.pingModel MODEL_ID
cswap config get codex.pingModel
cswap codex ping personal              # explicit request, even if already running
cswap codex ping 2                     # or by slot
cswap config set codex.autoPing true   # off by default; starts the shared worker
cswap codex ping --status              # check the worker and model
cswap config set codex.autoPing false  # stop Auto Ping only
```

See [background automation](background.md) for login behavior and troubleshooting. To test without installing a service, **instead** use `cswap config set --foreground-only codex.autoPing true`, then `cswap codex auto --ping-only --dry-run`. Omit `--dry-run` for real requests. Foreground `cswap auto` and `cswap codex auto` can also include Auto Ping alongside their usual switching work. `--once` performs one observation, not a wait; `--ping-only --once` exits 0 for a request, 1 for an error or 2 for no action. Disable Auto Ping before running `cswap config unset codex.pingModel`.

The worker checks enabled, locally saved ChatGPT accounts, including the native login. It never switches logins or selects a proxy account. It skips busy profiles, failed usage checks, incomplete 5h/weekly data and exhausted accounts. After a reset (including an already idle window on startup), it samples a 1–120 second delay per window. Confirmation takes at least four seconds; wakeups, network checks or a sleeping computer can delay dispatch. Both idle windows share one request. A zero percentage alone isn't enough: a fresh reading must still show a full window with a moving reset time. If ordinary use fixes that time first, the ping is skipped. This is a heuristic, not an atomic reservation with the provider. Attempts are recorded before sending, so even an uncertain result can suppress retries for the window.

Manual and automatic pings explicitly request `low` reasoning effort. Choose a model that supports it. Pings run `codex --no-daemon exec` with an empty temporary working directory, read-only sandbox, ephemeral session and `--ignore-user-config`. No project trust is granted. Built-in instructions and tool definitions may still consume tokens. Use a Codex version supporting those options.

### Ping history

```sh
cswap codex ping --status                  # worker, last successful ping and reset estimates
cswap codex ping --history                 # latest 20 events across saved accounts
cswap codex ping --history work --limit 5  # alias or slot number, newest first
```

These commands read local data only. Times use the local time zone. Reset estimates come from the scheduler’s last observations, not a fresh quota request. Each profile retains the latest 100 events in `ping-history.json`, independently of the claims in `ping.json`. Events include the time, model, trigger (manual, 5h, weekly or both), outcome and a short reason where relevant. They do not contain prompts, model output, tokens or email addresses.

`success` means the Codex process exited successfully, **not** that the provider started a window. A timeout leaves the outcome unknown. A pending check cancelled because of usage, an exhausted quota or unavailable readings is recorded as skipped. Routine polls, dry runs and events before this feature was installed are not recorded. A worker interrupted before it can save the result may leave a claim without an event; a history write error never causes another ping.

## Usage

For registered ChatGPT logins, cswap reads the primary and secondary limits directly from the ChatGPT usage endpoint. The list, status, dashboard, watch and switch views use the same bars and reset countdowns as Claude. The filled part shows percent used, the track shows what remains, and the labels use the actual window lengths. If ChatGPT reports extra limits for an account, their windows are rows below those, labelled with the limit's name and the window length, like Claude's per-model limits. The grey pace mark and the amber auto-switch line are as for Claude. Narrow terminals and piped output use text rows instead. The dashboard reuses readings for up to a minute; press `f` to refresh. This is a best-effort internal interface, not a billing API. A missing window, offline service, expired token or API-key login does not mean zero usage. No usage request is made for API keys.

When a check fails, the last numbers stay, as they do for Claude accounts. Once they are three minutes old they are headed by their age and the failure, for example `last read 6m ago (http-429)`. cswap then waits before it asks again, even if you press `f`: 30 seconds after the first failure, doubling up to 10 minutes, or longer if the server says so. Numbers belong to the account, not to its slot, so a reused slot starts empty.

When a saved login has expired, a usage check renews it with the same request Codex sends and saves the new login. The live login is left to Codex: a refresh token works only once, and if cswap and a running Codex sent it at the same moment, one of them would be refused. If it has expired, the usage says `login expired, run codex to renew it`. A login in a `cswap codex run` session is left to that session. `run` first renews a saved login that has expired or is about to, and doesn't start when the server refuses it or the renewed one can't be saved. If the server can't be reached, it starts anyway and Codex tries. `renewed login not saved` means the renewal worked but the new login couldn't replace the saved one. cswap keeps it and finishes the save at the next check, switch or run. A renewed login that doesn't match the account is kept too, but never put in its place. `sign in again` means the server refused the renewal for good. The command to run is shown with it: `cswap codex login <slot>`, or `codex login` for the live account. The last two states replace the usage bars; only `last seen 53% used · 2h ago` stays below them.

## The account a proxy uses

If you run a [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) proxy with ChatGPT accounts and its [`account-switch` plugin](https://github.com/Chaitanya-Keyal/cpa-plugin-account-switch), cswap can show and change the account the proxy uses. Install the plugin on the proxy first; its README has the steps. Without this setup, nothing changes and nothing is contacted.

```bash
cswap codex proxy --setup https://proxy.example.com   # asks for the proxy's key, or reads it from stdin
cswap codex proxy                                     # the proxy's accounts and the one in use
cswap codex proxy work                                # switch the proxy; this computer keeps its account
cswap codex proxy --auto on                           # let the proxy switch by itself; `off` to stop
cswap codex proxy --off                               # forget the address and the key
```

`cswap list`, the dashboard and `watch` then mark the account the proxy uses with `PROXY`, beside `ACTIVE` for this computer. An account that only the proxy has gets one line without bars. If several such accounts share an email, their workspace IDs appear in brackets. On the dashboard's switch page, and in `watch` after `s`, Enter switches this computer and `p` switches the proxy. For both, press `p`, wait for confirmation, then press Enter. If the proxy doesn't confirm the switch, check with `cswap codex proxy` before trying again: it may have switched even if its answer was lost.

- **The proxy has its own logins.** cswap never copies one to or from it, because a refresh token works only once. Sign in to each account on the proxy too. An account counts as the same one if both the email and the ChatGPT account ID match.
- **The usage bars already include the proxy.** The limits belong to the ChatGPT account, so what the proxy uses counts in the same numbers.
- **A slow proxy doesn't hold up a list.** cswap asks it in parallel with the usage checks and waits up to two seconds. Without an answer, one line says so and the mark is missing. The dashboard asks again every 30 seconds, or when you press `f`.
- **The key** is sent only to the address you saved, over HTTPS or to this computer (`http://localhost`), and never along a redirect.

### Automatic switching on the proxy

`cswap codex proxy --auto on` lets the proxy move on by itself when the account it uses is at its limit, signed out or disabled. This needs version 0.2.0 or newer of the [`account-switch` plugin](https://github.com/Chaitanya-Keyal/cpa-plugin-account-switch), which does the switching; its README has the exact rules.

- **It is a setting on the proxy, not in cswap.** It applies to everyone who uses the proxy and stays on after cswap is closed, until you turn it off. It is separate from [auto-switching on this computer](#auto-switching): neither turns the other on.
- **It needs a chosen account.** Until you choose one with `cswap codex proxy <account>`, it does nothing.
- **The proxy stays where it moved.** It doesn't go back when the earlier account has quota again. If you choose an account that is still at its limit, the next request moves the proxy on again.
- **Where you see it.** `cswap codex proxy` says whether it is on and, after an automatic switch, when it happened, from which account and why. While it is on, `cswap list` and `cswap codex list` say the same. The dashboard's auto-switch page (`g`) shows it too, and `p` turns it on, after a confirmation, or off.

`at its limit` in `cswap codex proxy` means a usage limit. `paused after an error` means the proxy leaves the account alone for a while after another kind of failure.

## Storage and concurrency

- The live Codex home is `$CODEX_HOME`, defaulting to `~/.codex`. Managing the live login requires a single, file-backed `auth.json` (ChatGPT or API key). Explicit `keyring`, `auto`, `ephemeral`, linked auth files and multi-session documents are unsupported. cswap does not change your live Codex config or OS keyring. Do not use this integration with centrally enforced authentication settings or custom endpoints.
- The index is `$CODEX_HOME/.cswap/accounts.json`. Saved credentials are in `$CODEX_HOME/.cswap/<account-id>/auth.json`. Login uses a temporary `.cswap/signin-*/` home. A renewed login that couldn't be saved waits in `renewal.json` beside that account's `auth.json`; signing in again or removing the account deletes it. The index contains identifiers and display information, not login tokens. The last usage readings are in `$CODEX_HOME/.cswap/usage.json`, and a proxy's address and key in `proxy.json`. **Protect the whole directory like a password**: inactive logins are plaintext Codex files. On POSIX the managed directories are 0700 and credentials are 0600. On Windows use a private user directory. `cswap purge` does not remove Codex profiles.
- The live account's credential lives in the normal `auth.json`, not a second active copy in a profile. Close plain Codex and IDE clients before switching and start a new session afterwards. Native write locks guard the file update, not the lifetime of an external client. cswap also holds them while it renews a saved login, because a refresh token works only once. Existing processes may retain the old login. Environment overrides and remote servers can also select a different account.
- Codex takes no lock while it renews the live login. If you switch when that login has expired or is within five minutes of it, Codex may be doing so. cswap then leaves a copy of the login in `other_sessions` in `auth.json`, where Codex saves the renewed one, waits up to five seconds, and takes it out again. Other cswap commands wait meanwhile. The renewed login is still lost, and the account needs a new sign-in, if the renewal takes longer than that, if Codex renews earlier because the server refused the login, if you switch to an API key, or with Codex older than 0.178.
- `run` uses a persistent, isolated `CODEX_HOME` and requires Codex with `--no-daemon`. Use an interactive session or `-- exec [--json] [prompt]`. Arbitrary subcommands and configuration overrides are not forwarded. Do not sign out or change accounts inside this session. Different inactive accounts can run in parallel. A running profile cannot be switched, replaced, removed or run again through cswap. The refusal names the session to close: its process number, name if it has one, folder, age and terminal. If cswap or the computer was stopped while a session was starting, cswap can't tell whether Codex still runs. The account then stays blocked, and the message names the `run.pid` file to delete once you have made sure that it doesn't. For the active account just run `codex`. Isolated profiles start with selected model and presentation preferences, not shared history, project trust, or MCP configuration. Ordinary switches use the normal home, **including its existing conversation history**. They are not a data isolation boundary.
