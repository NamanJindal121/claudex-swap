# JSON output reference

`cswap list --json`, `cswap status --json` and `cswap switch --json` print a single JSON object on stdout; human-readable notices go to stderr. The commands and an example are in the [README](../README.md#json-output-for-scripting).

## Contract

- Every payload carries a `schemaVersion` (currently `1`).
- On a handled error stdout is `{"schemaVersion":1,"error":{...}}` with a non-zero exit code.
- `--switch`/`--switch-to` report `{"switched": true|false, "from": …, "to": …, "reason": …}`.

## Codex in combined views

When there is a Codex account index or a configured proxy, `list --json` and `status --json` retain all Claude fields and add a `codex` object. Use `cswap claude list --json` / `cswap claude status --json` (or `--provider claude`) for the original shape, or `cswap codex list --json` / `cswap codex status --json` for just the nested object.

`codex` has `schemaVersion: 1`, `activeAccountNumber` (string or null) and `accounts`. Status includes only the managed active row. Each row has `number`, `label`, `alias`, `email`, `workspace`, `active`, `disabled` and `usage`. When `usage.state` is `ok`, `usage.windows` contains `seconds`, `usedPercent` and `resetAt` (Unix seconds or null) for each known window. If ChatGPT reports extra limits, `usage.scoped` lists their windows in the same shape plus `name`; a limit with two windows has two entries. An account with only extra limits has an empty `usage.windows`. Other states explain why usage is unavailable, and `usage.note`, if present, says what to do about it. The fields below can be added to a row. A read error can add `codex.error` without affecting the Claude fields. `cswap codex switch --json` returns `schemaVersion`, `provider` and the selected `to` account metadata, not login material.

| Field | Present when | Meaning |
|---|---|---|
| `plan` | an earlier or current check read the plan | `label` as the human views print it, `tier` as ChatGPT names it, and `fetchedAt`. ChatGPT does not report an expiry here, so there is no `expired`. |
| `usageFetchedAt`, `usageAgeSeconds` | `usage.state` is `ok` | How old the measurement is. |
| `lastGoodUsage`, `lastGoodFetchedAt`, `lastGoodAgeSeconds` | `usage.state` is not `ok` but an earlier check succeeded | The last numbers and their age. `lastGoodUsage` has the `windows` and `scoped` of `usage`, without a `state`. |
| `usageError` | `usage.state` is `unavailable` or `rate limited` and the request failed | The failure by kind, e.g. `http-429`, `timeout`, `bad-response`. The login states (`login expired`, `renewed login not saved`, `sign in again`, `API key`) are their own reason. |
| `usageRetryAt` | with `usageError` | Calls before this time repeat the answer without a new request. |
| `threshold` | a per-account threshold is set with `cswap codex threshold` | e.g. `85.0`; absent otherwise. |
| `usableAt` | the account is at a limit (`list` rows only) | ISO-8601: when it can be used again, the reset of its last full window. Every entry of `windows` counts; `scoped` ones do not. Judged on the last reading if it is at most five minutes old. |

`--usable-first` orders the rows as it does [for Claude](#optional-row-fields).

With [a proxy set up](codex.md#the-account-a-proxy-uses), `list` also has `proxy`: its `state` is `ok`, `unreachable` or `refused` (the proxy didn't accept the key), and `selected` is the `number` of the account it uses, or null if that isn't known or isn't one of `accounts`. `selectedOnlyOnProxy` is true only if the proxy reports using an account that has no local match. Each row then has `onProxy` and `proxyActive`: whether the proxy has a login for this account, and whether it uses it. Both are null unless `state` is `ok`. If the proxy's reading of an account's limits is newer than cswap's own, the row's windows and times are the proxy's. In `proxy`, `auto` is whether the proxy [switches by itself](codex.md#automatic-switching-on-the-proxy), or null if that isn't known or its plugin is too old to. `lastAutoSwitch` is its last automatic switch, or null: `from` and `to` are account `number`s, or null for a login that isn't one of `accounts`, `at` is the time, and `reason` is `limited`, `signed-out` or `disabled`.

`cswap codex switch --json` never prompts. With `--strategy` its result also has `switched`, `strategy` and `warnings` (the accounts skipped), and when nothing was switched the `reason`: `usage-unavailable`, `already-best`, `candidates-exhausted` or `no-valid-target`, with a `message`. `to` is then the account in use, or null without one. If a server is running, `daemonRestarted` indicates whether the explicit `--restart-daemon` option restarted it. `list` and `status` may include a `warning` when a daemon appears older than the disk login.

## Claude usage windows

Each account row has a `usage` object with `fiveHour` and `sevenDay` windows (`pct`, `resetsAt`).

- A window's `pct` is `null` when the usage API reported `utilization: null` for it.
- A window the account does not have (an Ultra account's `fiveHour`) is omitted.
- A per-model `scoped` window carries `probeAfter` (ISO-8601) when a setup-token's Fable probe (`usage.fableProbe`) found it used up: the row is kept as read, and Fable is not asked again before that time.
- Usage is served from a per-account cache: when the usage API is briefly unreachable, the last-known numbers are shown instead of nothing (the human view heads them with their age and the failure, e.g. `last read 6m ago (timeout)`).
- A window's `pct` is the figure as last read. Once its `resetsAt` has passed, that figure describes the window that ended; the human views print `?` for it, and the JSON is unchanged.
- `resetsAt` is not stable to the second. The usage API can return it with sub-second jitter, so two reads of the same window may differ (`2026-12-10T06:00:00.327962+00:00` and `2026-12-10T05:59:59.557971+00:00`), and a reading taken from the rate-limit headers is in whole seconds. To tell whether two readings belong to the same window, compare the parsed instants with a few seconds of tolerance rather than the strings; cswap allows 5 seconds when it makes the same comparison.

## Optional row fields

These apply to `list` rows and the managed active row from `status --json`. All are additive.

| Field | Present when | Meaning |
|---|---|---|
| `usageFetchedAt`, `usageAgeSeconds` | the row has decision-trusted usage | How old the measurement is. |
| `lastGoodUsage`, `lastGoodFetchedAt`, `lastGoodAgeSeconds` | `usage` is null but a last-known measurement exists: data too old to drive a decision (`usageStatus` stays `unavailable`), or a row in a non-`ok` state such as `token_expired` | Preserves the human display without making the account actionable. |
| `usageError` | `usage` is null and nothing else explains it (`usageStatus` is `unavailable`) | The last fetch failure by kind (e.g. `http-429`, `timeout`). |
| `usageRetryAt` | the cache is backing off from that failure | The time of the next attempt. |
| `disabled` | the account is held out of rotation with `cswap disable` | `true`; absent otherwise. |
| `threshold` | a per-account threshold is set with `cswap threshold` | e.g. `85.0`; absent otherwise, so a fleet that never sets a policy emits rows identical to before. |
| `alias` | an alias is set with `cswap alias` | e.g. `"dev"`; accounts without one omit the key. |
| `loginExpiresAt` | the stored login records when its refresh token expires | ISO-8601 UTC: the moment the slot will need `cswap login N`, so a script can warn a few days ahead instead of discovering `relogin_required`. Absent when Claude Code recorded no such date for that login. |
| `usableAt` | the account is at a limit, judged on `usage` (`list` rows only) | ISO-8601: when it can serve requests again, the `resetsAt` of the last full window to reset. The windows that count are the ones auto-switch weighs: `fiveHour`, `sevenDay` and the per-model windows named in `autoswitch.model`. Absent when the account is usable, its usage is unknown, or a full window carries no reset time. |
| `plan` | the slot's subscription plan has been read from the profile endpoint at least once | `label` as the human views print it (`Ultra`, `Max 5x`, `Pro`, `Team`, `Free`), the raw `tier`, then `organizationType`, `billingType`, `subscriptionStatus` and `planDisplayName` when the profile carried them, `expired` (`true` once the subscription is `canceled`, the account is back on the free tier and nothing is billed; the human views show that as a highlighted `Free`) and `fetchedAt`, the last successful profile read. Plans refresh on their own six-hour cadence, not with usage. |

`cswap list --json --usable-first` orders `accounts` by the same judgement: usable accounts first, then those with a `usableAt`, soonest first, then those at a limit with no known end, then those whose usage is unknown. Ties keep the usual order. Because it reads `usage`, a reading too old to act on counts as unknown. The human view orders the same way.

## Pace fields on weekly windows

Weekly windows (`sevenDay` and per-model `scoped` entries, never `fiveHour`) additively carry pace fields once the week is about a day old.

| Field | Meaning |
|---|---|
| `expectedPct` | Where usage would sit if spread evenly across the week. |
| `aheadOfPace` | `true` when meaningfully above that: the same signal the human views show as an `(ahead)`/`(ahead of pace)` marker. |
| `projectedExhaustionAt` | The current rate extrapolated into an ETA to 100%. |
| `willLastToReset` | Whether the quota will last to the reset at the current rate. |

The two projections stay `--json`-only, since a linear projection is too rough to present as fact in the UI.

## `cswap auto --json`

`cswap auto --json` emits an event stream instead: one JSON object per line (`{"schemaVersion":1,"event":"switch","ts":…, …}`) with kinds like `poll`, `switch`, `no-switch`, `account-quarantined`, `all-exhausted`, `error`. The contract is additive: new kinds and fields may appear, so scripts should ignore unknown ones.

Events about Codex accounts have kinds that start with `codex-`. They appear only with `codex.autoSwitch` on, or in `cswap codex auto --json`. Two have no Claude counterpart: `codex-waiting` (a switch waits until Codex is idle; `to` is the account, `waitingFor` lists what is running, and with `dryRun` it only would wait) and `codex-notice` (`message`: something to do after a switch).

## `cswap tokens --json`

`{"schemaVersion": 1, "hours": …, "totals": {…}, "prompts": […]}`. `totals` maps an account number (`"?"` when unknown) to `sent`, `received`, `calls`, `prompts`, `cacheRead`, `uncertainCalls` and `uncertainSent`. Each entry of `prompts`, oldest first, has `ts` (when it was sent, as a UTC ISO time like `2026-12-01T09:30:00Z`), `account`, `accounts`, `project` (folder name only), `calls`, `sent`, `received`, `cacheRead`, `peakContext` and `models` (model id → calls). No prompt or reply text is included.

Tokens are credited per API request, to the account that was active when the request was *sent* (a request in flight during a switch stays with the old account). `account` is the account that served a prompt's first request. `accounts` maps every account that paid for any of its requests to `calls`, `sent` and `received`. It has more than one key only when a switch happened while the prompt was being answered. In `totals`, such a prompt counts once in `prompts` under each of its accounts. Each API response is counted once, even when a resumed or forked session copies it into another transcript.

Known limitation: crediting by send time assumes a running Claude Code uses the new login from its first request after a switch. cswap's README says that holds on Linux and Windows (the credentials file is re-read when it changes) and that macOS caches the Keychain login for about 30 seconds. The transcripts do not record which login a request used, so this is not checked. It does not always hold: a running VS Code extension has been measured keeping its old login for hours (issue #612), and where the server's usage percentage disagrees with these figures, the server is right. `uncertainCalls` and `uncertainSent` count the requests sent within 60 seconds after a switch, whose account depends on that assumption; a longer gap like that one is not caught.

Accounts are keyed by slot number. `cswap move`, `swap` and `remove` renumber slots, so requests sent before one of them are listed under whichever account holds that number now.
