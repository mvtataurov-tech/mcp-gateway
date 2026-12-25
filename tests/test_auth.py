"""Week-4 tests: JWT auth middleware with cached JWKS (OAuth 2.1 resource server)."""

from __future__ import annotations

import json as _json
import time
from base64 import urlsafe_b64encode
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from core.auth import AuthError, JwksCache, JWTAuthenticator
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings

ISSUER = "https://auth.example.com"
AUDIENCE = "mcp-gateway"
JWKS_URL = "https://auth.example.com/.well-known/jwks.json"

_SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64url_uint(value: int) -> str:
    byte_length = (value.bit_length() + 7) // 8
    return urlsafe_b64encode(value.to_bytes(byte_length, "big")).decode().rstrip("=")


def jwks_document(key=None, kid: str = "key-1") -> dict[str, Any]:
    key = key or _SIGNING_KEY
    numbers = key.public_key().public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "kid": kid,
                "use": "sig",
                "alg": "RS256",
                "n": _b64url_uint(numbers.n),
                "e": _b64url_uint(numbers.e),
            }
        ]
    }


def make_token(key=None, kid: str = "key-1", **claim_overrides: Any) -> str:
    key = key or _SIGNING_KEY
    now = int(time.time())
    claims: dict[str, Any] = {"iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 300}
    claims.update(claim_overrides)
    return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


class ScriptedJwksFetcher:
    """Returns pre-canned JWKS documents in order; the last one repeats."""

    def __init__(self, *documents: dict[str, Any]) -> None:
        self._documents = list(documents) or [jwks_document()]
        self.calls = 0

    async def __call__(self) -> dict[str, Any]:
        document = self._documents[min(self.calls, len(self._documents) - 1)]
        self.calls += 1
        return document


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def auth_settings(**overrides: Any):
    return make_settings(
        auth_enabled=True,
        jwt_issuer=ISSUER,
        jwt_audience=AUDIENCE,
        jwks_url=JWKS_URL,
        **overrides,
    )


def echo_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}}
    )


def build_app(
    handler=echo_handler, fetcher: ScriptedJwksFetcher | None = None, **settings_overrides
):
    settings = auth_settings(**settings_overrides)
    app = create_app(settings, jwks_fetcher=fetcher or ScriptedJwksFetcher())
    mock_client = DownstreamClient(settings, transport=httpx.MockTransport(handler))

    tc = TestClient(app)
    tc.__enter__()  # runs lifespan → warms the JWKS cache via the scripted fetcher
    app.state.downstream_client = mock_client
    app.state.aggregator = ToolsAggregator(app.state.registry, mock_client)
    return tc, app


def bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


# --------------------------------------------------------------------------- #
# JwksCache — unit
# --------------------------------------------------------------------------- #
class TestJwksCache:
    async def test_loads_and_caches_keys(self):
        fetcher = ScriptedJwksFetcher()
        cache = JwksCache(JWKS_URL, ttl_s=300.0, fetcher=fetcher)

        key = await cache.get_signing_key("key-1")
        assert key.key_id == "key-1"
        assert cache.loaded is True

        await cache.get_signing_key("key-1")  # served from cache
        assert fetcher.calls == 1

    async def test_ttl_refresh(self):
        clock = FakeClock()
        fetcher = ScriptedJwksFetcher()
        cache = JwksCache(JWKS_URL, ttl_s=300.0, fetcher=fetcher, time_func=clock)

        await cache.get_signing_key("key-1")
        clock.advance(299.0)
        await cache.get_signing_key("key-1")  # still fresh
        assert fetcher.calls == 1

        clock.advance(2.0)  # TTL elapsed
        await cache.get_signing_key("key-1")
        assert fetcher.calls == 2

    async def test_unknown_kid_forces_refresh_and_picks_up_rotated_key(self):
        rotated = {
            "keys": [
                *jwks_document()["keys"],
                *jwks_document(_OTHER_KEY, kid="key-2")["keys"],
            ]
        }
        fetcher = ScriptedJwksFetcher(jwks_document(), rotated)
        now = [0.0]
        cache = JwksCache(JWKS_URL, ttl_s=300.0, fetcher=fetcher, time_func=lambda: now[0])
        authenticator = JWTAuthenticator(auth_settings(), cache)
        await cache.refresh()
        now[0] = 31.0  # past the minimum interval between forced refreshes

        claims = await authenticator.validate(make_token(_OTHER_KEY, kid="key-2"))

        assert claims["iss"] == ISSUER
        assert fetcher.calls == 2  # forced refresh discovered the rotated key


# --------------------------------------------------------------------------- #
# JWTAuthenticator — unit
# --------------------------------------------------------------------------- #
class TestJWTAuthenticator:
    def _authenticator(self) -> tuple[JWTAuthenticator, ScriptedJwksFetcher]:
        fetcher = ScriptedJwksFetcher()
        cache = JwksCache(JWKS_URL, ttl_s=300.0, fetcher=fetcher)
        return JWTAuthenticator(auth_settings(), cache), fetcher

    async def test_valid_token_returns_claims(self):
        authenticator, _ = self._authenticator()
        claims = await authenticator.validate(make_token())
        assert claims["iss"] == ISSUER
        assert claims["aud"] == AUDIENCE

    async def test_expired_token_rejected(self):
        authenticator, _ = self._authenticator()
        with pytest.raises(AuthError) as exc_info:
            await authenticator.validate(make_token(exp=int(time.time()) - 10))
        assert exc_info.value.reason == "token expired"

    async def test_wrong_audience_rejected(self):
        authenticator, _ = self._authenticator()
        with pytest.raises(AuthError):
            await authenticator.validate(make_token(aud="some-other-service"))

    async def test_wrong_issuer_rejected(self):
        authenticator, _ = self._authenticator()
        with pytest.raises(AuthError):
            await authenticator.validate(make_token(iss="https://evil.example.com"))

    async def test_bad_signature_rejected(self):
        authenticator, _ = self._authenticator()
        # signed by a different key but claiming kid=key-1 (public part of _SIGNING_KEY)
        with pytest.raises(AuthError):
            await authenticator.validate(make_token(key=_OTHER_KEY))

    async def test_missing_exp_is_rejected(self):
        authenticator, _ = self._authenticator()
        token = pyjwt.encode(
            {"iss": ISSUER, "aud": AUDIENCE, "iat": int(time.time())},
            _SIGNING_KEY,
            algorithm="RS256",
            headers={"kid": "key-1"},
        )
        with pytest.raises(AuthError):
            await authenticator.validate(token)

    async def test_malformed_token_rejected(self):
        authenticator, _ = self._authenticator()
        with pytest.raises(AuthError) as exc_info:
            await authenticator.validate("not-a-jwt")
        assert "malformed" in exc_info.value.reason


# --------------------------------------------------------------------------- #
# Auth middleware — gateway level
# --------------------------------------------------------------------------- #
class TestAuthMiddleware:
    def test_missing_token_returns_401(self):
        tc, _ = build_app()
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )

        assert resp.status_code == 401
        assert resp.headers.get("www-authenticate") == "Bearer"

    def test_valid_token_passes(self):
        tc, _ = build_app()
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs", **bearer(make_token())},
        )

        assert resp.status_code == 200
        assert resp.json()["result"] == {"echo": "ping"}

    def test_expired_token_returns_401(self):
        tc, _ = build_app()
        expired = make_token(exp=int(time.time()) - 10)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs", **bearer(expired)},
        )

        assert resp.status_code == 401

    def test_public_paths_skip_auth(self):
        tc, _ = build_app()

        assert tc.get("/healthz").status_code == 200
        assert tc.get("/metrics").status_code == 200

        readyz = tc.get("/readyz")
        assert readyz.status_code != 401  # public: 200 (healthy mocks) or 503, never 401
