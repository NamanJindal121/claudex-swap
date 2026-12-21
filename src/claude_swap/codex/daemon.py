"""Handle Codex's shared app server separately from login file ownership.

Codex 0.177 can reuse an in-memory login across CLI launches. The native
credential locks guard file writes, not this server's lifetime. Never restart
it without an explicit confirmation, or hold an auth lock while restarting.
"""

from __future__ import annotations

import json
import subprocess

from . import CodexError, codex_home
from .auth import Login

NOTE = (
    "Active marks the login on disk. The Codex server may still use the previous "
    "account. Start with `codex --no-daemon` or restart the server after saving work."
)
PROMPT = "Restart the shared Codex server to pick up this login? This may interrupt active sessions."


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
        subprocess.run(
            ["codex", "app-server", "daemon", "restart"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise CodexError(
            "Login selected on disk, but server restart was not confirmed. "
            "Use `codex --no-daemon` and verify /status."
        ) from None
