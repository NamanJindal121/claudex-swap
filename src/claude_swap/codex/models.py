"""Validate ping model IDs against the native Codex picker, not proxy aliases."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile

from ..exceptions import ConfigError

MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def available_models() -> list[str]:
    # Ask only on config set. Loading settings must never spawn Codex. Keep
    # project-local configuration out of the catalog, as for the ping itself.
    try:
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(
                ["codex", "debug", "models"], cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
            )
        catalog = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        catalog = None
    rows = catalog.get("models") if isinstance(catalog, dict) else None
    if isinstance(rows, list):
        names = dict.fromkeys(
            row["slug"] for row in rows
            if isinstance(row, dict) and row.get("visibility") == "list"
            and isinstance(row.get("slug"), str) and MODEL_ID.fullmatch(row["slug"])
        )
        if names:
            return list(names)
    raise ConfigError("Cannot verify codex.pingModel: no usable Codex model list. "
                      "Check your Codex installation and sign-in, then try 'codex debug models'.")


def validate_ping_model(value: str) -> None:
    names = available_models()
    if value not in names:
        choices = "\n".join(f"  {name}" for name in names)
        raise ConfigError(f"Unknown codex.pingModel {value!r}. Available Codex models:\n{choices}")
