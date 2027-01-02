"""Have Codex renew the login in use once it has expired.

A refresh token works once, and a running Codex holds this login in memory, so cswap
never sends the token itself. Codex reads auth.json again right before it renews, and
its shared server renews once for all its clients. But nothing keeps two separate Codex
programs from renewing at the same moment, so ask only while there is just one: the
shared server or, if none runs, a Codex started for this question alone.

As in openai/codex rust-v0.178.0 and rust-v0.179.0 (login/src/auth/manager.rs).
"""

from __future__ import annotations

import csv
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from claude_swap import spawn

from . import activity
from .auth import Login
from .daemon import _DETACHED

# Codex takes about a second, and waits up to 45 for an answer from OpenAI.
WAIT_S = 15


class OpenCodex(Exception):
    """A separate Codex is open and may renew the login itself at any moment."""


class _OwnServer(activity._Server):
    """A Codex server for one connection, which ends when that closes. It speaks lines
    of JSON on stdin and stdout.

    Never kill it: a renewal under way would be lost, and the login with it. After its
    input closes, Codex finishes what it is doing and exits within 45 seconds. Detached,
    so that Ctrl-C doesn't reach it either."""

    def _start(self, env: dict[str, str]) -> subprocess.Popen:
        return subprocess.Popen(
            ["codex", "app-server", "-c", 'cli_auth_credentials_store="file"'],
            # Without the variable it can connect to remote control, if that was turned on once.
            env=env | {"CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED": "1"}, cwd=env["CODEX_HOME"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_DETACHED,
        )

    def __exit__(self, *_exc) -> None:
        try:
            self._proxy.stdin.close()
        except OSError:
            pass
        threading.Thread(target=self._proxy.wait, daemon=True).start()

    def _connect(self) -> None:
        pass

    def _send(self, message: dict) -> None:
        self._write(json.dumps(message).encode() + b"\n")

    def _read(self) -> None:
        try:
            for line in self._proxy.stdout:
                self._inbox.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            self._inbox.put(None)


def _processes() -> dict[int, tuple[int, str]]:
    """The parent and program name of each process. Windows doesn't tell the parent: 0."""
    windows = sys.platform == "win32"
    command = ["tasklist", "/FO", "CSV", "/NH"] if windows else ["ps", "-axo", "pid=,ppid=,comm="]
    lines = spawn.run(command, capture_output=True, text=True, errors="replace", timeout=5,
                      check=True).stdout.splitlines()
    if windows:
        return {int(row[1]): (0, row[0]) for row in csv.reader(lines) if row}
    rows = (line.split(None, 2) for line in lines)
    return {int(pid): (int(parent), name.rsplit("/", 1)[-1]) for pid, parent, name in rows}


def _daemon_pids(home: Path, *names: str) -> set[int]:
    pids = set()
    for name in names:
        try:
            pids.add(json.loads((home / "app-server-daemon" / name).read_bytes())["pid"])
        except (OSError, ValueError, LookupError, TypeError):
            pass
    return pids


def _other_codex(home: Path, shared: bool, sessions: set[int]) -> bool:
    """Whether a Codex is open that may use this login, besides the shared server.
    ``sessions`` are those of ``cswap codex run``, which have logins of their own.
    True if it can't be told."""
    try:
        processes = _processes()
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    if os.getpid() not in processes:
        return True
    # The updater uses no login.
    apart = sessions | _daemon_pids(home, "daemon-updater.pid", "app-server-updater.pid")
    if shared:
        apart |= _daemon_pids(home, "daemon.pid", "app-server.pid")
    for pid, (_, name) in processes.items():
        if name.lower().startswith("codex"):
            seen = set()
            while pid in processes and pid not in apart | seen:  # npm's codex starts the real one
                seen.add(pid)
                pid = processes[pid][0]
            if pid not in apart:
                return True
    return False


def _ask(server: activity._Server) -> dict:
    """Codex renews a login that is due before it answers. The token is missing
    from the answer if its renewal was refused for good."""
    server.open()
    return server.call("getAuthStatus", includeToken=True, refreshToken=False)


def renew(login: Login, env: dict[str, str], sessions: set[int]) -> bool:
    """Ask Codex to renew ``login``, which it saves in auth.json. True if the login
    was refused for good. False says nothing: the file shows whether it was renewed."""
    home = Path(env["CODEX_HOME"])
    shared = not activity._no_listener(activity.socket_path(home))
    if _other_codex(home, shared, sessions):
        raise OpenCodex
    until = time.monotonic() + WAIT_S
    try:
        if shared:
            with activity._Server(until) as server:
                token = _ask(server)["authToken"]
            if token == login.access or Login.read(home) != login:
                return False
            # The server has another login in memory, or this one was refused. Only a
            # Codex that has just read the file can tell which.
        with _OwnServer(until, env) as server:
            answer = _ask(server)
        return answer["authMethod"] == "chatgpt" and answer["authToken"] is None
    except (OSError, ValueError, LookupError, TypeError, AttributeError, queue.Empty):
        return False
