"""Read a single file-backed Codex login. Preserve the original bytes on switch.

JWT claims are local display/identity hints, not proof of authorization. In
particular a workspace ID alone can represent many different people.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import CodexError


def read_config(home: Path) -> dict:
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = {}
    except ValueError:
        raise CodexError("Cannot parse Codex config.toml.") from None
    return config


def check_storage(home: Path) -> None:
    config = read_config(home)
    if config.get("cli_auth_credentials_store", "file") != "file":
        raise CodexError("Switching requires file-backed Codex credentials. "
                         "Keyring, auto and ephemeral stores are not modified.")
    if config.get("chatgpt_base_url", "https://chatgpt.com/backend-api") != "https://chatgpt.com/backend-api":
        raise CodexError("Custom ChatGPT endpoints are not supported.")
    if config.get("forced_login_method") or config.get("forced_chatgpt_workspace_id"):
        raise CodexError("This Codex home has login restrictions; refusing to switch.")


def _claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims if isinstance(claims, dict) else {}
    except (IndexError, ValueError, UnicodeError):
        return {}


def same_account(one: str | None, other: str | None) -> bool:
    """Whether two access tokens name the same user and workspace."""
    def account(token: str | None) -> tuple:
        auth = _claims(token or "").get("https://api.openai.com/auth") or {}
        return auth.get("chatgpt_user_id"), auth.get("chatgpt_account_id")

    return all(account(one)) and account(one) == account(other)


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Login:
    uid: str
    email: str
    workspace: str
    raw: bytes = field(repr=False)
    access: str | None = field(default=None, repr=False)
    expires: int | None = None

    @classmethod
    def read(cls, home: Path) -> Login | None:
        path = home / "auth.json"
        if path.is_symlink():
            raise CodexError("Cannot manage a linked Codex auth.json.")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        return cls.parse(raw)

    @property
    def expired(self) -> bool:
        return self.expires is not None and self.expires <= time.time()

    @property
    def renewal_due(self) -> bool:
        """Whether Codex renews this login the next time it uses it. As in Codex 0.179.0:
        from five minutes before it expires, or eight days after the last renewal if the
        token doesn't say when it expires."""
        if not self.access or not json.loads(self.raw)["tokens"].get("refresh_token"):
            return False
        if self.expires is not None:
            return self.expires <= time.time() + 300
        try:
            last = datetime.fromisoformat(json.loads(self.raw)["last_refresh"])
            return time.time() - last.timestamp() > 8 * 86400
        except (KeyError, TypeError, ValueError):
            return False

    @classmethod
    def parse(cls, raw: bytes) -> Login:
        try:
            doc = json.loads(raw)
            if not isinstance(doc, dict) or doc.get("other_sessions"):
                raise CodexError("Expected one Codex login, not a multi-session store.")
            mode = doc.get("auth_mode")
            key = doc.get("OPENAI_API_KEY")
            if isinstance(key, str) and key.strip() and mode in (None, "apikey") and not doc.get("tokens"):
                return cls(_digest("api", key), "", "", raw)
            if mode not in (None, "chatgpt") or key:
                raise CodexError("Only ChatGPT and API-key Codex logins are supported.")
            tokens = doc["tokens"]
            access = tokens["access_token"]
            if not isinstance(access, str) or not access or not access.isascii() or not access.isprintable():
                raise ValueError
            claims = _claims(tokens["id_token"])
            auth = claims.get("https://api.openai.com/auth", {})
            user = auth.get("chatgpt_user_id") or claims.get("sub")
            workspace = tokens.get("account_id") or auth.get("chatgpt_account_id")
            if (not isinstance(user, str) or not user or not isinstance(workspace, str)
                    or not re.fullmatch(r"[\w.-]+", workspace, re.ASCII)):
                raise CodexError("Cannot identify both the Codex user and workspace. Sign in again.")
            email = claims.get("email", "")
            if not isinstance(email, str) or not email.isprintable() or "@" not in email:
                email = ""
            # Decoding is a consistency check, not signature verification.
            access_claims = _claims(access)
            access_auth = access_claims.get("https://api.openai.com/auth", {})
            if (any(info.get("chatgpt_account_id") not in (None, workspace)
                    for info in (auth, access_auth))
                    or (auth.get("chatgpt_user_id") and access_auth.get("chatgpt_user_id")
                        and auth["chatgpt_user_id"] != access_auth["chatgpt_user_id"])):
                raise CodexError("Conflicting Codex identity claims. Sign in again.")
            exp = access_claims.get("exp")
            return cls(_digest("chatgpt", user, workspace), email, workspace, raw,
                       access, exp if isinstance(exp, int) else None)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise CodexError("Invalid Codex auth.json. Sign in again with Codex.") from None
