"""``Mcp-Session-Id`` handling between agents and the gateway.

A downstream session id is never handed to the agent as is: it is wrapped into
``gw1.<server>.<session>.<mac>`` where the MAC also covers the caller identity.
Another user presenting the same value is rejected. The token is stateless, so
any pod holding the same key accepts it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from typing import Any

from core.config import Settings

PREFIX = "gw1."
# Pseudo server name of sessions the gateway issues itself (multi-server initialize).
GATEWAY = "*"


def principal_of(claims: dict[str, Any] | None, bearer_token: str | None) -> str | None:
    """Stable opaque identity of the caller; None when the caller is anonymous."""
    if claims and claims.get("sub") is not None:
        identity = f"sub\0{claims.get('iss', '')}\0{claims['sub']}"
    elif bearer_token:
        identity = f"token\0{bearer_token}"
    else:
        return None
    return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode(text: str) -> str:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8")


class SessionCodec:
    def __init__(self, key: bytes) -> None:
        self._key = key

    @classmethod
    def from_settings(cls, settings: Settings) -> SessionCodec:
        source = settings.session_secret or settings.te_client_secret
        if not source:
            return cls(secrets.token_bytes(32))
        return cls(hashlib.sha256(f"mcp-gateway-session\0{source}".encode()).digest())

    def _mac(self, server: str, session_id: str, principal: str | None) -> str:
        message = "\0".join((server, session_id, principal or "")).encode("utf-8", "surrogatepass")
        return _encode(hmac.new(self._key, message, hashlib.sha256).digest())

    def wrap(self, server: str, session_id: str, principal: str | None) -> str:
        return (
            f"{PREFIX}{_encode(server.encode())}.{_encode(session_id.encode())}."
            f"{self._mac(server, session_id, principal)}"
        )

    def unwrap(self, token: str, principal: str | None) -> tuple[str, str] | None:
        """``(server, downstream_session_id)`` or None for a forged/foreign token."""
        parts = token.removeprefix(PREFIX).split(".")
        if not token.startswith(PREFIX) or len(parts) != 3 or not token.isascii():
            return None
        try:
            server, session_id = _decode(parts[0]), _decode(parts[1])
        except (binascii.Error, UnicodeError, ValueError):
            return None
        if not hmac.compare_digest(parts[2], self._mac(server, session_id, principal)):
            return None
        return server, session_id
