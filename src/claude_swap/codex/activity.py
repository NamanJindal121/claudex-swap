"""Ask Codex's shared server what a restart would interrupt.

``codex app-server proxy`` relays bytes to the server's socket, which speaks
JSON-RPC in WebSocket text frames. Requests and fields are those of openai/codex
rust-v0.179.0 (app-server-protocol v2, experimental API). They are internal to
Codex, so an answer in any other shape is an error here, never "idle".
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import CodexError, codex_home

_TIMEOUT_S = 10
# The server labels its own requests to OpenAI with the name of the client that
# connects, except for this one, which Codex uses for its management commands.
_CLIENT = {"name": "codex_app_server_daemon", "version": "0"}
_WAITS = {"waitingOnApproval": "your approval", "waitingOnUserInput": "your answer"}


@dataclass(frozen=True)
class Activity:
    """``replies`` and ``commands`` say what is running, ``failed`` holds the
    folders of sessions whose last reply failed."""

    replies: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def running(self) -> tuple[str, ...]:
        return self.replies + self.commands

    @property
    def summary(self) -> str:
        """What is running, in a few words. Only for when something is."""
        more = f" (and {len(self.running) - 1} more)" if len(self.running) > 1 else ""
        return self.running[0] + more


class _Server:
    """One connection, until the time ``until``. Reads on a thread, so that no answer
    can block forever."""

    def __init__(self, until: float | None = None, env: dict[str, str] | None = None) -> None:
        self._proxy = self._start(env)
        self._until = until or time.monotonic() + _TIMEOUT_S
        self._id = 0
        self._inbox: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _start(self, env: dict[str, str] | None) -> subprocess.Popen:
        return subprocess.Popen(
            ["codex", "app-server", "proxy"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self._proxy.stdin.close()
        except OSError:
            pass
        self._proxy.kill()
        self._proxy.wait()

    def open(self) -> None:
        self._connect()
        self.call("initialize", clientInfo=_CLIENT, capabilities={"experimentalApi": True})
        self._send({"method": "initialized"})

    def _connect(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._write(
            "GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        if self._next() is None:
            raise ValueError("no connection")

    def call(self, method: str, **params) -> dict:
        self._id += 1
        self._send({"id": self._id, "method": method, "params": params})
        while (message := self._next()) is not None:
            if message.get("id") == self._id and "method" not in message:
                return message["result"]
        raise ValueError("connection closed")

    def _next(self) -> dict | None:
        return self._inbox.get(timeout=max(0, self._until - time.monotonic()))

    def _write(self, data: bytes) -> None:
        self._proxy.stdin.write(data)
        self._proxy.stdin.flush()

    def _send(self, message: dict) -> None:
        data = json.dumps(message).encode()
        mask = os.urandom(4)
        size = len(data)
        length = bytes([0x80 | size]) if size < 126 else b"\xfe" + struct.pack(">H", size)
        self._write(b"\x81" + length + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def _read(self) -> None:
        try:
            stream = self._proxy.stdout
            if b" 101 " not in stream.readline():
                return
            while stream.readline().strip():
                pass
            self._inbox.put({})
            text = b""
            while head := stream.read(2):
                size = head[1] & 127
                if size > 125:
                    size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
                data = stream.read(size)
                if head[0] & 15 > 1:  # not text: a ping or a goodbye
                    continue
                text += data
                if head[0] & 128:
                    self._inbox.put(json.loads(text))
                    text = b""
        except (OSError, ValueError, IndexError):
            pass
        finally:
            self._inbox.put(None)


def auth_status(server: _Server) -> dict:
    """The login a server uses. Codex renews one that is due before it answers. The
    token is missing from the answer if its renewal was refused for good."""
    server.open()
    return server.call("getAuthStatus", includeToken=True, refreshToken=False)


def _short(command: str) -> str:
    """A command for one line of text, without leading ``NAME=value`` pairs,
    which can hold secrets."""
    line = " ".join("".join(c if c.isprintable() else " " for c in command).split())
    line = re.sub(r"^(?:\w+=(?:'[^']*'|\"[^\"]*\"|\S*) )+", "", line)
    return line if len(line) <= 60 else line[:59] + "…"


def _folder(path: str) -> str:
    try:
        path = str("~" / Path(path).relative_to(Path.home()))
    except ValueError:
        pass
    return "".join(c for c in path if c.isprintable())


def _look(server: _Server) -> Activity:
    replies, commands, failed = [], [], []
    loaded = server.call("thread/loaded/list")
    if loaded["nextCursor"] is not None:
        raise ValueError("partial list")
    for thread_id in loaded["data"]:
        thread = server.call("thread/read", threadId=thread_id, includeTurns=False)["thread"]
        folder, status = _folder(thread["cwd"]), thread["status"]
        if status["type"] == "active":
            waits = [_WAITS[flag] for flag in status["activeFlags"] if flag in _WAITS]
            replies.append(f"Codex is waiting for {waits[0]} in {folder}" if waits
                           else f"a reply is still running in {folder}")
        elif status["type"] == "systemError":
            failed.append(folder)
        elif status["type"] not in ("idle", "notLoaded"):
            raise ValueError("unknown status")
        for terminal in server.call("thread/backgroundTerminals/list", threadId=thread_id)["data"]:
            commands.append(f"`{_short(terminal['command'])}` is still running in {_folder(terminal['cwd'])}")
    return Activity(*(tuple(dict.fromkeys(items)) for items in (replies, commands, failed)))


def socket_path(home: Path) -> Path:
    return home / "app-server-control" / "app-server-control.sock"


def _no_listener(path: Path) -> bool:
    """Whether the socket is missing, or left over from a server that was killed."""
    if not os.path.lexists(path):
        return True
    try:
        with socket.socket(socket.AF_UNIX) as probe:
            probe.connect(str(path))
    except ConnectionRefusedError:
        return True
    except (OSError, AttributeError):  # AttributeError: Python has no AF_UNIX on Windows
        pass
    return False


def activity() -> Activity | None:
    """What Codex's server is doing, or None when none runs."""
    if _no_listener(socket_path(codex_home())):
        return None
    try:
        with _Server() as server:
            server.open()
            return _look(server)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, queue.Empty):
        raise CodexError(
            "Codex's server didn't say what it is doing. It may be busy, or a version cswap doesn't know."
        ) from None
