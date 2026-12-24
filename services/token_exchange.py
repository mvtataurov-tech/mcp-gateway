"""RFC 8693 Token Exchange + per-service scope policy (week 6).

Flow (see docs/SECURITY.md for the sequence diagram)::

    Agent --JWT--> Gateway --JWKS validate--> Gateway --token exchange--> IdP
    Gateway --exchanged token--> mcp-server

Design:
  * :class:`TokenExchangeService` POSTs a form-encoded request to the IdP
    token endpoint (``grant_type=urn:ietf:params:oauth:grant-type:token-exchange``)
    with the agent's JWT as ``subject_token``, the target service audience and
    the scopes required by the operation;
  * exchanged tokens are cached in-process keyed by
    ``(sha256(subject_token), audience, scopes)`` — the raw subject token is
    never used as a cache key nor written to logs (hash only);
  * scope policy mirrors mcp-server's ``services.yaml``: GET/HEAD operations
    use ``scopes_read``, everything else uses ``scopes_write``;
  * every failure raises :class:`TokenExchangeError` whose ``reason`` goes to
    logs while clients only ever see the sanitized message (JSON-RPC -32001).
"""

from __future__ import annotations

import hashlib
import time
from typing import Any, Callable, Iterable

import httpx
import structlog

from core.config import Settings

logger = structlog.get_logger("mcp_gateway.token_exchange")

# RFC 8693 constants.
GRANT_TYPE_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"

# JSON-RPC methods that map to read-only (GET-equivalent) downstream operations.
RPC_READ_METHODS = frozenset({"tools/list", "resources/list", "prompts/list", "ping"})
READ_HTTP_METHODS = frozenset({"GET", "HEAD"})

# Sanitized client-facing message for every exchange rejection (-32001).
UNAUTHORIZED_MESSAGE = "Unauthorized"


class TokenExchangeError(Exception):
    """Token exchange failed.

    ``reason`` is log-only (never echoed to clients); the router maps every
    instance to a strict JSON-RPC error -32001 with :data:`UNAUTHORIZED_MESSAGE`.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- #
# Scope policy (compatible with mcp-server services.yaml semantics)
# --------------------------------------------------------------------------- #
def effective_http_method(rpc_method: str) -> str:
    """Map a JSON-RPC method to its downstream HTTP-method equivalent.

    List/ping operations are read-only; everything else (``tools/call``,
    ``resources/read``, custom methods, ...) is treated as a write operation —
    the safe default when no per-tool annotation is known.
    """
    return "GET" if rpc_method in RPC_READ_METHODS else "POST"


def scopes_for_method(method: str, scopes_read: Iterable[str], scopes_write: Iterable[str]) -> list[str]:
    """mcp-server policy: GET/HEAD -> ``scopes_read``, all other methods -> ``scopes_write``."""
    if method.upper() in READ_HTTP_METHODS:
        return list(scopes_read)
    return list(scopes_write)


def agent_granted_scopes(claims: dict[str, Any]) -> set[str]:
    """Extract granted scopes from JWT claims (``scope`` string or ``scp`` list)."""
    raw = claims.get("scope")
    if raw is None:
        raw = claims.get("scp", [])
    if isinstance(raw, str):
        parts: list[str] = raw.split()
    elif isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        return set()
    return {part for part in parts if part}


def missing_required_scopes(claims: dict[str, Any], required: Iterable[str]) -> list[str]:
    """Required scopes the agent's subject token does not carry (pre-exchange check)."""
    granted = agent_granted_scopes(claims)
    return [scope for scope in required if scope not in granted]


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #
class TokenExchangeService:
    """RFC 8693 client with a short-lived, hash-keyed token cache.

    The transport is injectable (``httpx.MockTransport``) for deterministic
    tests; ``time_func`` makes the cache TTL testable without sleeping.
    """

    #: seconds shaved off ``expires_in`` so a cached token never expires mid-flight
    _EXPIRY_SKEW_S = 30.0

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        time_func: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._time_func = time_func
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(settings.te_timeout_s), transport=transport)
        # (sha256(subject_token), audience, scopes) -> (access_token, expires_at)
        self._cache: dict[tuple[str, str, tuple[str, ...]], tuple[str, float]] = {}

    @property
    def configured(self) -> bool:
        """True when exchange is enabled and an IdP token endpoint is set."""
        return self._settings.token_exchange_enabled and bool(self._settings.idp_token_url)

    async def exchange(self, subject_token: str, audience: str, scopes: list[str]) -> str:
        """Exchange the agent's JWT for a service-scoped access token.

        Returns the exchanged ``access_token``; raises :class:`TokenExchangeError`
        on IdP rejection, transport failure or a malformed response.
        """
        cache_key = (hashlib.sha256(subject_token.encode("utf-8")).hexdigest(), audience, tuple(scopes))
        cached = self._cache.get(cache_key)
        if cached is not None and cached[1] > self._time_func():
            return cached[0]

        form: dict[str, str] = {
            "grant_type": GRANT_TYPE_TOKEN_EXCHANGE,
            "subject_token": subject_token,
            "subject_token_type": SUBJECT_TOKEN_TYPE_ACCESS_TOKEN,
            "audience": audience,
        }
        if scopes:
            form["scope"] = " ".join(scopes)
        if self._settings.te_client_id:
            form["client_id"] = self._settings.te_client_id
        if self._settings.te_client_secret:
            form["client_secret"] = self._settings.te_client_secret

        try:
            response = await self._client.post(self._settings.idp_token_url, data=form)
        except httpx.HTTPError as exc:
            # transport-level failure: type name goes to logs, not to clients
            raise TokenExchangeError(f"idp unreachable ({type(exc).__name__})") from exc

        if response.status_code >= 400:
            logger.warning("te.idp_rejected", status=response.status_code, audience=audience)
            raise TokenExchangeError(f"idp rejected exchange (http={response.status_code})")

        try:
            data: Any = response.json()
        except ValueError as exc:
            raise TokenExchangeError("malformed idp response") from exc

        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise TokenExchangeError("missing access_token in idp response")

        ttl = self._cache_ttl_for(data)
        self._cache[cache_key] = (token, self._time_func() + ttl)
        logger.info("te.exchanged", audience=audience, scopes=len(scopes), cache_ttl_s=round(ttl, 1))
        return token

    def _cache_ttl_for(self, data: dict[str, Any]) -> float:
        """Cache TTL = min(configured cap, expires_in - skew), floored at 1s."""
        raw_expires = data.get("expires_in")
        if raw_expires is None:
            return self._settings.te_cache_ttl_s
        try:
            expires_in = float(raw_expires)
        except (TypeError, ValueError):
            return self._settings.te_cache_ttl_s
        return max(min(self._settings.te_cache_ttl_s, expires_in - self._EXPIRY_SKEW_S), 1.0)

    async def aclose(self) -> None:
        await self._client.aclose()
