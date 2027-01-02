"""Handle Codex's shared app server separately from login file ownership.

Codex 0.177 can reuse an in-memory login across CLI launches. The native
credential locks guard file writes, not this server's lifetime. Never restart
it without an explicit confirmation or a check that it is idle, or hold an auth
lock while restarting.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import time
from contextlib import suppress

from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.fsutil import atomic_write_text

from . import CodexError, activity, codex_home
from .auth import Login, same_account

NOTE = (
    "Active marks the login on disk. The Codex server may still use the previous "
    "account. Start with `codex --no-daemon` or restart the server after saving work."
)
PROMPT = (
    "Restart the shared Codex server to pick up this login? Running turns get up to a "
    "minute to finish, then are interrupted. Background commands stop."
)
# Codex 0.179.0 waits shutdownGraceSeconds for running turns (60 by default, 300 at
# most), then stops and starts the server. Giving up before it does leaves none running.
_RESTART_TIMEOUT_S = 400
_ANSWER_S = 2
_DETACHED = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
             else {"start_new_session": True})


def may_be_stale() -> bool:
    """Whether the server may use another account than the one in auth.json. It doesn't
    if it started after the file was last written. But a renewal writes the file too,
    so ask an older server. Its answer holds until the server or the file changes."""
    home = codex_home()
    sock = activity.socket_path(home)
    try:
        if not sock.is_socket():
            return False
        # A credential rename changes ctime even when it preserves mtime.
        times = [sock.stat().st_ctime_ns, (home / "auth.json").stat().st_ctime_ns]
    except OSError:
        return False
    if times[0] > times[1]:
        return False
    path = home / ".cswap" / "server.json"
    try:
        known = json.loads(path.read_bytes())
        if known["times"] == times:
            return known["stale"] is not False
    except (OSError, ValueError, LookupError, TypeError):
        pass
    try:
        stale = not _uses(Login.read(home))
    except (CodexError, OSError, ValueError, LookupError, TypeError, AttributeError, queue.Empty):
        return True
    with suppress(ClaudeSwitchError, OSError):
        atomic_write_text(path, json.dumps({"times": times, "stale": stale}), follow_symlinks=False)
    return stale


def _uses(login: Login) -> bool:
    """Whether the server has the account of ``login``, maybe with older tokens."""
    if not login.access or login.renewal_due:  # asking could make Codex renew it
        raise ValueError("not asked")
    with activity._Server(time.monotonic() + _ANSWER_S) as server:
        token = activity.auth_status(server)["authToken"]
    return token == login.access or same_account(token, login.access)


def running() -> bool:
    try:
        result = subprocess.run(
            ["codex", "app-server", "daemon", "version"], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=4, check=True,
        )
        data = json.loads(result.stdout)
        return isinstance(data, dict) and data.get("status") == "running"
    except (OSError, subprocess.SubprocessError, ValueError):
        return may_be_stale()


def restart(expected_uid: str) -> None:
    try:
        current = Login.read(codex_home())
        if not current or current.uid != expected_uid:
            raise CodexError("The live login changed. Codex server not restarted.")
        # Detached: ending it halfway, by Ctrl-C or a timeout, would leave no server running.
        command = subprocess.Popen(
            ["codex", "app-server", "daemon", "restart"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_DETACHED,
        )
        if command.wait(_RESTART_TIMEOUT_S):
            raise subprocess.SubprocessError
    except (OSError, subprocess.SubprocessError):
        raise CodexError(
            "Login selected on disk, but the Codex server restart was not confirmed. "
            "The server may be stopped. Run `codex app-server daemon restart`, then check /status."
        ) from None
