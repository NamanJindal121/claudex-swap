"""Handle Codex's shared app server separately from login file ownership.

Codex 0.177 can reuse an in-memory login across CLI launches. The native
credential locks guard file writes, not this server's lifetime. Never restart
it without an explicit confirmation or a check that it is idle, or hold an auth
lock while restarting.
"""

from __future__ import annotations

import json
import os
import subprocess

from . import CodexError, codex_home
from .auth import Login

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
_DETACHED = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
             else {"start_new_session": True})


def may_be_stale() -> bool:
    """A credential rename changes ctime even when it preserves mtime."""
    home = codex_home()
    sock = home / "app-server-control" / "app-server-control.sock"
    try:
        return sock.is_socket() and sock.stat().st_ctime_ns <= (home / "auth.json").stat().st_ctime_ns
    except OSError:
        return False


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
