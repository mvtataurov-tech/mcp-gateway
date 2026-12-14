"""GatewayAuthProvider: JWKS-валидация входящих Bearer + 401/403 ошибки."""

import json
import time
from typing import Any

import jwt as pyjwt

from mcp_gateway.auth import (
    GatewayAuthProvider,
    _extract_scopes,
    build_auth_provider,
)
from mcp_gateway.config import Settings, get_settings


def _provider(jwks: dict[str, Any], **kwargs: Any) -> GatewayAuthProvider:
    async def fetch() -> dict[str, Any]:
        return jwks

    return GatewayAuthProvider(
        jwks_fetcher=fetch,
        audience=kwargs.pop("audience", "mcp-gateway"),
        issuer_url=kwargs.pop("issuer_url", "https://idp.test"),
        **kwargs,
    )


async def test_valid_token_returns_verified_token(jwks, make_token) -> None:
    provider = _provider(jwks)
    verified = await provider.verify_token(make_token())
    assert verified is not None
    assert verified.client_id == "agent-x"
    assert verified.scopes == ["orders.read"]
    assert verified.claims["sub"] == "user-42"


async def test_scope_string_variant(jwks, make_token) -> None:
    provider = _provider(jwks)
    token = make_token({"scopes": None, "scope": "orders.read orders.write"})
    verified = await provider.verify_token(token)
    assert verified is not None
    assert verified.scopes == ["orders.read", "orders.write"]


async def test_expired_token_rejected(jwks, make_token) -> None:
    provider = _provider(jwks)
    token = make_token({"exp": int(time.time()) - 600})
    assert await provider.verify_token(token) is None


async def test_wrong_audience_rejected(jwks, make_token) -> None:
    provider = _provider(jwks)
    token = make_token({"aud": "some-other-service"})
    assert await provider.verify_token(token) is None


async def test_wrong_issuer_rejected(jwks, make_token) -> None:
    provider = _provider(jwks)
    token = make_token({"iss": "https://evil.idp"})
    assert await provider.verify_token(token) is None


async def test_bad_signature_rejected(jwks, other_rsa_keypair) -> None:
    """Токен подписан чужим ключом, но kid совпадает — подпись не проходит."""
    provider = _provider(jwks)
    token = pyjwt.encode(
        {
            "iss": "https://idp.test",
            "aud": "mcp-gateway",
            "sub": "user-42",
            "exp": int(time.time()) + 300,
        },
        other_rsa_keypair,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )
    assert await provider.verify_token(token) is None


async def test_garbage_token_rejected(jwks) -> None:
    provider = _provider(jwks)
    assert await provider.verify_token("not.a.jwt") is None


async def test_missing_kid_falls_back_to_all_keys(jwks, rsa_keypair) -> None:
    """Токен без kid — пробуем все ключи кэша."""
    provider = _provider(jwks)
    token = pyjwt.encode(
        {"iss": "https://idp.test", "aud": "mcp-gateway", "exp": int(time.time()) + 300},
        rsa_keypair,
        algorithm="RS256",
    )
    verified = await provider.verify_token(token)
    assert verified is not None
    # client_id отсутствует → fallback на sub.
    assert verified.client_id == "user-42"


# --- handle_auth_error: 401 vs 403 без утечки деталей токена (шаг 8, п.3) ----


async def test_handle_auth_error_scope_maps_to_403(jwks) -> None:
    """Недостаточно scopes → 403: сообщение содержит 'scope'."""
    provider = _provider(jwks)
    response = await provider.handle_auth_error(
        None, RuntimeError("Token lacks required scope for tool call")
    )
    assert response.status_code == 403
    body = json.loads(response.body)
    assert body["error"] == "invalid_token"


async def test_handle_auth_error_generic_maps_to_401(jwks) -> None:
    provider = _provider(jwks)
    response = await provider.handle_auth_error(
        None, RuntimeError("Invalid or expired token")
    )
    assert response.status_code == 401
    body = json.loads(response.body)
    assert body["error"] == "invalid_token"
    # Ни stacktrace, ни деталей токена в ответе.
    decoded = response.body.decode()
    assert "eyJ" not in decoded
    assert len(body["error_description"]) <= 300


def test_extract_scopes() -> None:
    assert _extract_scopes({"scopes": ["a", "b"]}) == ["a", "b"]
    assert _extract_scopes({"scope": "a b"}) == ["a", "b"]
    assert _extract_scopes({}) == []


def test_build_auth_provider_dev_mode(monkeypatch) -> None:
    """Без JWKS-URL — None (dev-mode), сервер стартует."""
    monkeypatch.setenv("MCP_AUTH_ENABLED", "true")
    monkeypatch.delenv("MCP_OIDC_JWKS_URL", raising=False)
    get_settings.cache_clear()
    try:
        assert build_auth_provider(get_settings()) is None
    finally:
        get_settings.cache_clear()


def test_build_auth_provider_disabled(monkeypatch) -> None:
    monkeypatch.setenv("MCP_AUTH_ENABLED", "false")
    monkeypatch.setenv("MCP_OIDC_JWKS_URL", "https://idp.test/certs")
    get_settings.cache_clear()
    try:
        assert build_auth_provider(get_settings()) is None
    finally:
        get_settings.cache_clear()


def test_build_auth_provider_from_settings(monkeypatch) -> None:
    monkeypatch.setenv("MCP_OIDC_JWKS_URL", "https://idp.test/certs")
    monkeypatch.setenv("MCP_RESOURCE_AUDIENCE", "mcp-gateway")
    get_settings.cache_clear()
    try:
        provider = build_auth_provider(get_settings())
        assert isinstance(provider, GatewayAuthProvider)
    finally:
        get_settings.cache_clear()


def test_settings_defaults(monkeypatch) -> None:
    for var in (
        "MCP_RESOURCE_AUDIENCE",
        "MCP_JWT_ALGORITHM",
        "MCP_RATE_LIMIT_RPM",
        "MCP_AUTH_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.resource_audience == "mcp-gateway"
    assert settings.jwt_algorithm == "RS256"
    assert settings.rate_limit_rpm == 120
    assert settings.auth_enabled is True
