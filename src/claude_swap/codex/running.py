"""Who has an account open in ``cswap codex run``: ``run.pid`` in its profile.

The file names a process and when that process started, because a process number
is given out again, after a restart for example. cswap enters itself before it
starts Codex and Codex afterwards. If only cswap was killed in between, nobody
knows whether Codex runs, and two programs on one login can cost the account its
sign-in. So whatever can't be told from the file counts as open, and the message
names the file. Callers hold cswap's index lock.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from claude_swap.fsutil import atomic_write_text
from claude_swap.printer import abbreviate_path, describe_session
from claude_swap.process_detection import (
    PID_REUSE_SLACK_S, ClaudeSession, is_pid_alive, process_start_ticks, process_started_at, session_hosts,
)


@dataclass(frozen=True)
class Session:
    """A session that is open, or, if not ``sure``, may be."""

    file: Path
    sure: bool = False
    pid: int = 0  # 0: not known
    cwd: str = ""
    started_ms: int = 0

    def refusal(self, account: str) -> str:
        """Why ``account`` can't be used now, and which session to close."""
        if self.sure:
            text = (f"{account} is open in `cswap codex run` (PID {self.pid}). "
                    "Exit that session first, then retry.")
        else:
            text = (f"{account} may still be open in `cswap codex run`. Exit that session first, then retry. "
                    f"If there is none, delete {abbreviate_path(str(self.file))}")
        if not self.pid:
            return text
        shown = ClaudeSession(self.pid, "", self.cwd, self.started_ms, "", "", name=self._name())
        return f"{text}\n  {describe_session(shown, session_hosts([shown])[0])}"

    def _name(self) -> str | None:
        """The name Codex gave the session or the user set, from the list Codex
        0.179.0 appends each new name to (rollout/src/session_index.rs)."""
        with suppress(OSError, ValueError, LookupError, TypeError, AttributeError):
            last = (self.file.parent / "session_index.jsonl").read_text(encoding="utf-8").splitlines()[-1]
            entry = json.loads(last)
            if self.started_ms and datetime.fromisoformat(entry["updated_at"]).timestamp() * 1000 >= self.started_ms:
                return entry["thread_name"]
        return None


def _start(pid: int) -> int | None:
    """When the process started, or None when unknowable. Each system has a unit of
    its own, so there is no second way to ask: the two couldn't be compared."""
    if sys.platform == "win32":
        return _windows_start(pid)
    if sys.platform == "linux":
        ticks = process_start_ticks(pid)
        return int(ticks) if ticks else None
    return process_started_at(pid)


def _windows_start(pid: int) -> int | None:
    import ctypes
    from ctypes import byref, wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(process, *map(byref, times)):
            return None
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        kernel32.CloseHandle(process)


def _same_process(pid: int, start: int) -> bool | None:
    """Whether the live process ``pid`` is the one that started at ``start``, or
    None when that can't be told."""
    now = _start(pid)
    if type(start) is not int or now is None:
        return None
    if sys.platform in ("linux", "win32"):  # exact, and never changes
        return now == start
    return now <= start + PID_REUSE_SLACK_S  # clock time; a number is only reused later


def enter(file: Path, pid: int, *, starting: bool = False) -> dict:
    """Write ``pid`` down as the process that has the account open."""
    cwd = ""
    with suppress(OSError):  # the folder can be gone
        cwd = os.getcwd()
    entry = {"pid": pid, "start": _start(pid), "cwd": cwd, "startedAt": int(time.time() * 1000),
             "starting": starting}
    atomic_write_text(file, json.dumps(entry), follow_symlinks=False)
    return entry


def leave(file: Path, entry: dict) -> None:
    """Remove ``entry``, unless another session has entered itself since."""
    with suppress(OSError, ValueError):
        if json.loads(file.read_bytes()) == entry:
            file.unlink()


def find(file: Path) -> Session | None:
    """The session that has the account open. None if there is none for certain,
    and then the file of an ended one is deleted."""
    try:
        entry = json.loads(file.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return Session(file)
    if type(entry) is int:  # as cswap 0.4.0 wrote it; 0 while it started Codex
        entry = {"pid": entry}
    pid = entry.get("pid") if isinstance(entry, dict) else None
    if type(pid) is not int or not 2 <= pid < 2**31:
        return Session(file)
    same = _same_process(pid, entry.get("start")) if is_pid_alive(pid) else False
    if same is False:
        if entry.get("starting"):
            return Session(file)
        with suppress(OSError):
            file.unlink()
        return None
    cwd, started = entry.get("cwd"), entry.get("startedAt")
    return Session(file, sure=same is True, pid=pid, cwd=cwd if isinstance(cwd, str) else "",
                   started_ms=started if type(started) is int else 0)
