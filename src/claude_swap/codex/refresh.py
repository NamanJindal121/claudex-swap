"""Renew an expired ChatGPT login with the request Codex itself sends.

A refresh token works once, so the caller must hold the login's write locks
from reading it until its successor is saved. See ``Store.renew``.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime
from http.client import HTTPException

from claude_swap.oauth import open_no_redirect

from . import CodexError

_ISSUER = "https://auth.openai.com"
_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
# Codex can point renewals elsewhere. Leave such a login to Codex.
_OVERRIDES = ("CODEX_REFRESH_TOKEN_URL_OVERRIDE", "CODEX_APP_SERVER_LOGIN_CLIENT_ID")
# Any other status is a server or proxy in trouble, whatever its body says.
_REFUSED = (400, 401, 403)
_DEAD = {"invalid_grant", "refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated"}


class DeadLogin(Exception):
    """The server refused this refresh token for good. Only a new sign-in helps."""


NO_MATCH = "it doesn't match this account, sign in again"


class Unsaved(CodexError):
    """The login was renewed, but couldn't replace the saved one. ``note`` says what's
    next in a few words for a list, and ``help`` in full."""

    def __init__(self, note: str, help: str = "") -> None:
        super().__init__(f"The renewed Codex login is not saved{'. ' + help if help else ': ' + note + '.'}")
        self.note = note


def _client_id(tokens: dict) -> str | None:
    """The client that issued this login, or None if it isn't OpenAI's own service."""
    if any(os.environ.get(name, "").strip() for name in _OVERRIDES):
        return None
    origin = tokens.get("oauth_provenance")
    if origin is None:
        return _CLIENT_ID
    if origin["issuer"].rstrip("/") != _ISSUER:
        return None
    return origin["client_id"]


def _error_code(body: bytes) -> str | None:
    doc = json.loads(body)
    error = doc.get("error")
    code = error.get("code") if isinstance(error, dict) else error
    return code or doc.get("code")


def can_renew(raw: bytes) -> bool:
    try:
        tokens = json.loads(raw)["tokens"]
        return bool(tokens.get("refresh_token") and _client_id(tokens))
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def renew(raw: bytes, timeout: float = 8) -> bytes | None:
    """The same login with new tokens, or None if a later attempt may work."""
    doc = json.loads(raw)
    tokens = doc["tokens"]
    request = urllib.request.Request(
        f"{_ISSUER}/oauth/token", method="POST",
        data=json.dumps({"grant_type": "refresh_token", "client_id": _client_id(tokens),
                         "refresh_token": tokens["refresh_token"]}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "claudex-swap"},
    )
    try:
        with open_no_redirect(request, timeout=timeout) as response:
            reply = json.loads(response.read(512 * 1024))
        # Like Codex, take whatever was sent: the old refresh token may be spent.
        fresh = {name: reply[name] for name in ("id_token", "access_token", "refresh_token")
                 if reply.get(name) and isinstance(reply[name], str)}
        if not fresh:
            return None
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code not in _REFUSED:
                return None
            try:
                code = _error_code(exc.read(64 * 1024))
            except (OSError, HTTPException, ValueError, AttributeError):
                return None
        if isinstance(code, str) and code.lower() in _DEAD:
            raise DeadLogin from None
        return None
    except (OSError, HTTPException, ValueError, TypeError, AttributeError):
        return None
    # Codex keeps the workspace it signed in to, whatever the new token claims.
    tokens.update(fresh)
    doc["last_refresh"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return json.dumps(doc, indent=2).encode()
