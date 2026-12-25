"""JWT validation — OAuth 2.1 Resource Server middleware with cached JWKS.

Design:
  * ``JwksCache`` fetches the JWKS document over HTTP, caches keys for a TTL
    and force-refreshes on an unknown ``kid`` (key rotation). A lock makes
    concurrent refreshes single-flight; the fetcher is injectable for tests;
  * ``JWTAuthenticator.validate`` checks signature + ``iss``/``aud``/``exp``
    via PyJWT (``exp`` is additionally required explicitly);
  * ``install_auth_middleware`` rejects unauthenticated requests with a strict
    JSON-RPC error envelope (-32001 Unauthorized, HTTP 401) before the body is
    even buffered; probes and metrics are public;
  * week 6: on success the validated bearer token is stashed as
    ``request.state.bearer_token`` — it becomes the RFC 8693 ``subject_token``
    for per-service exchanges in :mod:`services.token_exchange`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

import httpx
import jwt as pyjwt
import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from core.config import Settings
from models.jsonrpc import ErrorCode, jsonrpc_error_response

logger = structlog.get_logger("mcp_gateway.auth")

JWKSFetcher = Callable[[], Awaitable[dict[str, Any]]]

# Paths reachable without a bearer token (probes + metrics scrape).
PUBLIC_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})


class AuthError(Exception):
    """Token/JWKS validation failed.

    ``reason`` is for logs; clients always see a generic -32001 (no claim details).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _default_jwks_fetcher(jwks_url: str) -> JWKSFetcher:
    async def fetch() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0)) as client:
            response = await client.get(jwks_url)
            response.raise_for_status()
            data: Any = response.json()
            if not isinstance(data, dict):
                raise AuthError("jwks document is not a JSON object")
            return data

    return fetch


class JwksCache:
    """TTL-cached JWKS with refresh-on-unknown-kid."""

    def __init__(
        self,
        jwks_url: str | None,
        ttl_s: float = 300.0,
        fetcher: JWKSFetcher | None = None,
        time_func: Callable[[], float] = time.monotonic,
    ) -> None:
        self._jwks_url = jwks_url
        self._ttl_s = ttl_s
        self._fetcher = fetcher or (_default_jwks_fetcher(jwks_url) if jwks_url else None)
        self._time_func = time_func
        self._keys: dict[str, pyjwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._loaded = False
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        """True when a URL or an explicit fetcher is available."""
        return self._fetcher is not None

    @property
    def loaded(self) -> bool:
        """True after the first successful JWKS load (used by /readyz)."""
        return self._loaded

    @property
    def key_count(self) -> int:
        return len(self._keys)

    def _is_stale(self) -> bool:
        if self._fetched_at is None:
            return True
        return self._time_func() - self._fetched_at >= self._ttl_s

    async def get_signing_key(self, kid: str | None) -> pyjwt.PyJWK:
        """Resolve a verification key; refreshes on staleness or unknown kid."""
        if kid is not None:
            cached = self._keys.get(kid)
            if cached is not None and not self._is_stale():
                return cached
        # TTL-based (re)load first; a kid still unknown afterwards forces a
        # second, rotation-refresh (the IdP may have published new keys).
        await self.refresh(force=False)
        if kid is not None and kid not in self._keys:
            await self.refresh(force=True)

        key = self._keys.get(kid) if kid else None
        if key is None and kid is None and len(self._keys) == 1:
            key = next(iter(self._keys.values()))  # single-key fallback (no kid in header)
        if key is None:
            raise AuthError(f"unknown signing key (kid={kid!r})")
        return key

    async def refresh(self, force: bool = False) -> int:
        """(Re)load the JWKS document; returns the number of keys."""
        async with self._lock:
            if not force and self._loaded and not self._is_stale():
                return len(self._keys)
            if self._fetcher is None:
                raise AuthError("no jwks url configured")
            data = await self._fetcher()
            if isinstance(data, dict) and not data.get("keys"):
                raise AuthError("empty jwks document")
            try:
                jwk_set = pyjwt.PyJWKSet.from_dict(data)
            except Exception as exc:  # PyJWT raises various errors on bad documents
                raise AuthError("malformed jwks document") from exc
            keys = {jwk.key_id: jwk for jwk in jwk_set.keys if jwk.key_id}
            if not keys:
                raise AuthError("empty jwks document")
            self._keys = keys
            self._fetched_at = self._time_func()
            self._loaded = True
            logger.info("auth.jwks_refreshed", keys=len(keys))
            return len(keys)

    async def warm(self) -> bool:
        """Best-effort initial load at startup; returns success flag."""
        try:
            await self.refresh(force=True)
            return True
        except Exception as exc:
            logger.warning("auth.jwks_warm_failed", error_type=type(exc).__name__)
            return False


class JWTAuthenticator:
    """Validates bearer tokens: signature + iss/aud/exp against cached JWKS."""

    def __init__(self, settings: Settings, jwks_cache: JwksCache | None = None) -> None:
        self._settings = settings
        self.jwks_cache = jwks_cache or JwksCache(settings.jwks_url or None, ttl_s=settings.jwks_cache_ttl_s)

    async def validate(self, token: str) -> dict[str, Any]:
        try:
            header = pyjwt.get_unverified_header(token)
        except pyjwt.PyJWTError as exc:
            raise AuthError("malformed token") from exc

        kid = header.get("kid") if isinstance(header, dict) else None
        jwk = await self.jwks_cache.get_signing_key(kid if isinstance(kid, str) else None)

        try:
            return pyjwt.decode(
                token,
                key=jwk.key,
                algorithms=list(self._settings.jwt_algorithms),
                issuer=self._settings.jwt_issuer or None,
                audience=self._settings.jwt_audience or None,
                options={"require": ["exp", "iss", "aud"]},
            )
        except pyjwt.ExpiredSignatureError as exc:
            raise AuthError("token expired") from exc
        except pyjwt.InvalidTokenError as exc:
            raise AuthError(f"invalid token ({type(exc).__name__})") from exc


def _unauthorized() -> JSONResponse:
    """Strict JSON-RPC error envelope (-32001) with HTTP 401 + WWW-Authenticate.

    The body carries no claim details (no reason, no kid, no path) — the reason
    code stays in structured logs only.
    """
    return JSONResponse(
        status_code=401,
        content=jsonrpc_error_response(None, ErrorCode.UNAUTHORIZED, "Unauthorized"),
        headers={"WWW-Authenticate": "Bearer"},
    )


def install_auth_middleware(app: FastAPI, authenticator: JWTAuthenticator) -> None:
    """Register the Bearer-token guard (skips probes/metrics and OPTIONS)."""
    settings: Settings = app.state.settings

    @app.middleware("http")
    async def jwt_guard(request: Request, call_next):
        if not settings.auth_enabled or request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
            return await call_next(request)

        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            logger.warning("auth.missing_token", path=request.url.path)
            return _unauthorized()

        try:
            claims = await authenticator.validate(token.strip())
        except AuthError as exc:
            # reason is log-only; the client sees the strict -32001 envelope
            logger.bind(target_server=None).warning("auth.rejected", reason=exc.reason, path=request.url.path)
            return _unauthorized()

        request.state.claims = claims
        # RFC 8693 subject_token for per-service exchanges (week 6)
        request.state.bearer_token = token.strip()
        return await call_next(request)
