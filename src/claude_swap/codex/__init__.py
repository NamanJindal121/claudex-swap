"""Codex CLI accounts, independent of Claude Code's stores and OAuth flows."""

from __future__ import annotations

import os
from pathlib import Path

from claude_swap.exceptions import ClaudeSwitchError


class CodexError(ClaudeSwitchError):
    """A user-facing error that never includes credential contents."""


def codex_home() -> Path:
    override = os.environ.get("CODEX_HOME")
    return Path(override).expanduser().absolute() if override else Path.home() / ".codex"


def configured() -> bool:
    root = codex_home() / ".cswap"
    return (root / "accounts.json").is_file() or (root / "proxy.json").is_file()
