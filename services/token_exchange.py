"""RFC 8693 Token Exchange + per-service scope policy (week 6).

Flow (see docs/SECURITY.md for the sequence diagram)::

    Agent --JWT--> Gateway --JWKS validate--> Gateway --token exchange--> IdP
    Gateway --exchanged token--> mcp-server

Design:
  * :class:`TokenExchangeService` POSTs a form-encoded request to the IdP
    token endpoint (``grant_type=urn:ietf:params:oauth:grant-type:token-exchange``)
    with the agent's JWT as ``subject_token``, the target service audience and
    the scopes required by the operation;
  * exchanged tokens are cached in a bounded LRU keyed by
    ``(sha256(subject_token), audience, scopes)`` — the raw subject token is
    never used as a cache key nor written to logs (hash only); an entry never
    outlives ``expires_in`` or the subject token's ``exp``, and concurrent
    misses for one key make a single IdP request;
  * :meth:`TokenExchangeService.service_token` obtains the gateway's own token
    (``client_credentials``) for background ``tools/list`` and readiness;
  * scope policy mirrors mcp-server's ``services.yaml``: GET/HEAD operations
    use ``scopes_read``, everything else uses ``scopes_write``;
  * every failure raises :class:`TokenExchangeError` whose ``reason`` goes to
    logs while clients only ever see the sanitized message (JSON-RPC -32001).
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from typing import Any

import httpx
import jwt as pyjwt
import structlog
from prometheus_client import Counter, Gauge

from core.config import Settings
from core.observability import REGISTRY

logger = structlog.get_logger("mcp_gateway.token_exchange")

# RFC 8693 constants.
GRANT_TYPE_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
GRANT_TYPE_CLIENT_CREDENTIALS = "client_credentials"

TOKEN_CACHE_SIZE = Gauge(
    "mcp_gateway_token_cache_size", "Cached downstream tokens", registry=REGISTRY
)
TOKEN_CACHE_REQUESTS = Counter(
    "mcp_gateway_token_cache_requests_total",
    "Downstream token lookups by result",
    ["result"],
    registry=REGISTRY,
)

CacheKey = tuple[str, str, tuple[str, ...]]

# JSON-RPC methods that map to read-only (GET-equivalent) downstream operations.
RPC_READ_METHODS = frozenset(
    {
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    }
)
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
    if rpc_method in RPC_READ_METHODS or rpc_method.startswith("notifications/"):
        return "GET"
    return "POST"


def scopes_for_method(
    method: str, scopes_read: Iterable[str], scopes_write: Iterable[str]
) -> list[str]:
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
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.te_timeout_s), transport=transport
        )
        # (sha256(subject_token), audience, scopes) -> (access_token, expires_at)
        self._cache: OrderedDict[CacheKey, tuple[str, float]] = OrderedDict()
        self._locks: dict[CacheKey, asyncio.Lock] = {}

    @property
    def configured(self) -> bool:
        """True when exchange is enabled and an IdP token endpoint is set."""
        return self._settings.token_exchange_enabled and bool(self._settings.idp_token_url)

    async def exchange(self, subject_token: str, audience: str, scopes: list[str]) -> str:
        """Exchange the agent's JWT for a service-scoped access token.

        Returns the exchanged ``access_token``; raises :class:`TokenExchangeError`
        on IdP rejection, transport failure or a malformed response.
        """
        digest = hashlib.sha256(subject_token.encode("utf-8", "surrogatepass")).hexdigest()
        form = {
            "grant_type": GRANT_TYPE_TOKEN_EXCHANGE,
            "subject_token": subject_token,
            "subject_token_type": SUBJECT_TOKEN_TYPE_ACCESS_TOKEN,
        }
        return await self._cached(
            (digest, audience, tuple(scopes)), form, self._subject_lifetime(subject_token)
        )

    async def service_token(self, audience: str, scopes: list[str]) -> str:
        """The gateway's own token (``client_credentials``) for background calls."""
        form = {"grant_type": GRANT_TYPE_CLIENT_CREDENTIALS}
        return await self._cached(("", audience, tuple(scopes)), form, None)

    def _lookup(self, key: CacheKey) -> str | None:
        cached = self._cache.get(key)
        if cached is None or cached[1] <= self._time_func():
            return None
        self._cache.move_to_end(key)
        TOKEN_CACHE_REQUESTS.labels(result="hit").inc()
        return cached[0]

    async def _cached(self, key: CacheKey, form: dict[str, str], lifetime: float | None) -> str:
        token = self._lookup(key)
        if token is not None:
            return token
        lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                token = self._lookup(key)  # another caller may have filled it
                if token is not None:
                    return token
                TOKEN_CACHE_REQUESTS.labels(result="miss").inc()
                _, audience, scopes = key
                token, data = await self._request(form, audience, list(scopes))
                ttl = self._cache_ttl_for(data)
                if lifetime is not None:
                    ttl = min(ttl, lifetime)
                if ttl > 0:
                    self._store(key, token, ttl)
                logger.info(
                    "te.exchanged", audience=audience, scopes=len(scopes), cache_ttl_s=round(ttl, 1)
                )
                return token
        finally:
            if not lock.locked():
                self._locks.pop(key, None)

    def _store(self, key: CacheKey, token: str, ttl: float) -> None:
        now = self._time_func()
        self._cache[key] = (token, now + ttl)
        self._cache.move_to_end(key)
        if len(self._cache) > self._settings.te_cache_max_entries:
            for stale in [k for k, (_, expires_at) in self._cache.items() if expires_at <= now]:
                del self._cache[stale]
            while len(self._cache) > self._settings.te_cache_max_entries:
                self._cache.popitem(last=False)
        TOKEN_CACHE_SIZE.set(len(self._cache))

    async def _request(
        self, form: dict[str, str], audience: str, scopes: list[str]
    ) -> tuple[str, dict[str, Any]]:
        form = {**form, "audience": audience}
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
        except (ValueError, RecursionError) as exc:
            raise TokenExchangeError("malformed idp response") from exc

        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise TokenExchangeError("missing access_token in idp response")
        return token, data

    def _subject_lifetime(self, subject_token: str) -> float | None:
        """Seconds until the subject token's ``exp`` (None for opaque tokens)."""
        try:
            exp = pyjwt.decode(subject_token, options={"verify_signature": False}).get("exp")
            return None if exp is None else float(exp) - time.time()
        except (pyjwt.PyJWTError, TypeError, ValueError):
            return None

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
