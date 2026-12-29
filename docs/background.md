# Background automation

One service per OS user runs the features you explicitly enable. All three default to off. Install cswap in a stable location before enabling them: the service runs that installation, not whichever checkout is open later.

For [Codex Auto Ping](codex.md#auto-ping) without switching accounts:

```sh
cswap config set codex.pingModel gpt-6-luna  # example; choose a supported native ID
cswap config set codex.autoPing true         # real requests consume usage
cswap background status                      # also: cswap codex ping --status
```

You can close the terminal. For [Claude switching](auto-switch.md) or [native Codex switching](codex.md#auto-switching), separately set `claude.backgroundSwitch` or `codex.backgroundSwitch` to `true`. Neither is necessary for a proxy that handles its own switching. `codex.autoSwitch` still controls only whether foreground `cswap auto` includes Codex switching. Don't run a foreground switcher, menu bar switcher or cron job for the same accounts alongside the service.

Set a feature to `false` to turn it off. The service checks toggles every three seconds; work already underway may finish. Disabling the last feature stops and unregisters the service. `unset` restores the inherited value, which may still be true. Disable all features before uninstalling cswap.

## Login and recovery

- Linux and WSL with a working systemd user manager: `cswap-auto.service`. Inspect with `systemctl --user status cswap-auto.service`. The service runs while the user manager runs; closing the **last login** may stop it. cswap does not enable lingering or keep WSL awake.
- macOS: the `com.cswap.background` LaunchAgent runs in the logged-in GUI session, separately from the menu bar app.
- Windows: Task Scheduler runs a `cswap-background-<SID>` task at interactive sign-in, without elevation.

The service uses the executable paths and account directory overrides present at registration. Use `cswap background sync` after moving the installation, changing these paths or manually editing settings. It reconciles the login registration with current preferences. A reported running worker means it wrote a heartbeat within the last 15 seconds, not that a provider accepted a request. A missing heartbeat immediately after setup can mean the worker is still starting.

If the service manager is unavailable, the enable command reports an error and restores the setting. For foreground use only, run `cswap config set --foreground-only codex.autoPing true`, then `cswap codex auto --ping-only` (optionally `--dry-run`). The foreground command stops when you close it. A dry run does not stop another process from sending real pings.
