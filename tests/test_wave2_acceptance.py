"""Приёмочная верификация волны 2: security-тесты и breaker-aware /ready.

Закрывает оставшиеся пункты критериев приёмки:
  * Безопасность: поддельный X-Forwarded-For не подменяет IP вызывающего
    (middleware берёт request.client.host — socket peer, не заголовок);
    токен с будущим nbf (> leeway) не подтверждается; client_id со спецсимволами
    (\\r\\n, :, ..) проходит через resolve_caller_key и ключи rate-limiter'а
    без искажений (RESP bulk — binary-safe);
  * Интеграция: /ready → 503 при открытом CircuitBreaker (реестр FIX(S3));
    half_open probe отказом не считается.

Примечание про respx: моки httpx — собственные gated-заглушки AsyncClient и
httpx.MockTransport/ASGITransport; respx в dev-зависимостях нет, а ограничение
волны 2 запрещает новые внешние зависимости (покрытие эквивалентное).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_gateway import downstream
from mcp_gateway import server as gateway_server
from mcp_gateway.auth import GatewayAuthProvider
from mcp_gateway.backends import RedisRateLimiter
from mcp_gateway.config import get_settings
from mcp_gateway.health import get_health_router
from mcp_gateway.ratelimit import RateLimiter
from mcp_gateway.resilience import CircuitBreaker, CircuitBreakerRegistry
from mcp_gateway.resp_client import encode_command
from tests.conftest import SPEC_PATH


@dataclass
class FakeAccess:
    """Дакл-тип AccessToken из fastmcp-контекста."""

    token: str = "user-token"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["mcp.invoke"])
    claims: dict[str, Any] = field(default_factory=dict)


# --- Безопасность: подделка X-Forwarded-For ------------------------------------


def test_middleware_uses_socket_ip_not_x_forwarded_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """XFF-заголовок не подменяет IP вызывающего для ключа rate-limiter'а.

    Middleware create_app ставит в contextvar ``request.client.host`` (socket
    peer соединения), а не заголовок X-Forwarded-For: подделка XFF атакующим
    не позволяет ни уйти от своего ip:-ключа, ни отравить чужой бакет.
    """
    monkeypatch.setenv("MCP_OPENAPI_SPEC_PATH", str(SPEC_PATH))
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()

    seen: list[str | None] = []
    real_set = gateway_server.set_current_client_ip  # type: ignore[attr-defined]

    def spy(ip: str | None) -> Any:
        seen.append(ip)
        return real_set(ip)

    monkeypatch.setattr(gateway_server, "set_current_client_ip", spy)
    try:
        app = gateway_server.create_app()
        # client=(...) у TestClient — socket peer запроса (scope["client"]).
        client = TestClient(app, client=("10.0.0.1", 5555))
        response = client.get("/health", headers={"X-Forwarded-For": "203.0.113.77"})
        assert response.status_code == 200
    finally:
        get_settings.cache_clear()

    assert seen, "middleware не вызывался"
    # В contextvar ушёл socket IP, а не подделанный заголовок.
    assert all(ip == "10.0.0.1" for ip in seen)


# --- Безопасность: токен с будущим nbf ------------------------------------------


def _provider(jwks: dict[str, Any]) -> GatewayAuthProvider:
    async def fetch() -> dict[str, Any]:
        return jwks

    return GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )


async def test_future_nbf_token_rejected(
    jwks: dict[str, Any], make_token: Callable[..., str]
) -> None:
    """nbf в будущем (> leeway 30s) → токен ещё не активен → verify_token None."""
    provider = _provider(jwks)
    token = make_token({"nbf": int(time.time()) + 600})
    assert await provider.verify_token(token) is None


async def test_past_nbf_token_accepted(
    jwks: dict[str, Any], make_token: Callable[..., str]
) -> None:
    """nbf в прошлом — нормальный токен подтверждается (контракт не сломан)."""
    provider = _provider(jwks)
    token = make_token({"nbf": int(time.time()) - 60})
    verified = await provider.verify_token(token)
    assert verified is not None


# --- Безопасность: спецсимволы в client_id ---------------------------------------


def test_resolve_caller_key_special_chars_passthrough() -> None:
    """client_id со спецсимволами — ключ как есть (префиксы не ломаются)."""
    weird = "agent:x\r\n../etc/passwd"
    access = FakeAccess(client_id=weird)
    assert downstream.resolve_caller_key(access) == weird


def test_encode_command_bulk_is_byte_safe_with_crlf() -> None:
    """CRLF внутри bulk-полезной нагрузки не фреймится ($-length считается в БАЙТАХ)."""
    payload = "rl:a\rb:c\r\nd"  # 11 байт, включая \r и \r\n внутри значения
    encoded = encode_command("EVAL", "s", 1, payload)
    assert f"${len(payload.encode())}\r\n{payload}\r\n".encode() in encoded


async def test_redis_limiter_special_char_key_intact() -> None:
    """Спецсимвольный client_id доходит до Redis-ключа без искажений."""

    class EvalSpy:
        def __init__(self) -> None:
            self.calls: list[tuple[int, str]] = []

        async def eval(self, script: str, numkeys: int, *args: object) -> int:
            self.calls.append((numkeys, str(args[0])))
            return 1

    spy = EvalSpy()
    limiter = RedisRateLimiter(client=spy)
    decision = await limiter.allow("agent:x\r\n../etc", limit=5, window_seconds=60.0)
    assert decision.allowed is True
    numkeys, key = spy.calls[0]
    assert numkeys == 1
    assert "agent:x\r\n../etc" in key  # ключ содержит subject целиком


async def test_local_limiter_special_char_key() -> None:
    """Local backend: спецсимвольный ключ — обычный dict-ключ, лимит точен."""
    limiter = RateLimiter(limit=1, window_seconds=60.0)
    key = "agent:x\r\n../etc"
    assert (await limiter.check(key)).allowed is True
    assert (await limiter.check(key)).allowed is False


# --- Интеграция: /ready при открытом CircuitBreaker ------------------------------


async def test_ready_503_when_breaker_open() -> None:
    """Любой open-breaker в реестре → /ready 503 (K8s выводит pod из балансировки)."""
    registry = CircuitBreakerRegistry()
    breaker = CircuitBreaker(name="orders", failure_threshold=1, recovery_timeout=30.0)
    registry.register(breaker)

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"

    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True, breaker_registry=registry))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert "orders" in body["error"]  # имя открытого breaker'а в диагностике


async def test_ready_200_when_breaker_half_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """half_open (идёт probe-восстановление) отказом НЕ считается → ready."""
    # FIX: healthy-path /ready читает get_settings() (redis-проба); без dev-mode
    # валидатор Settings падал на «MCP_OIDC_JWKS_URL не задан» — тест падал из-за
    # конфигурации окружения, а не из-за логики half_open.
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()
    try:
        registry = CircuitBreakerRegistry()
        breaker = CircuitBreaker(name="orders", failure_threshold=1, recovery_timeout=30.0)
        registry.register(breaker)
        # Прямой перевод в half_open: probe ещё не подтвердил восстановление —
        # readiness не должен ронять pod на весь recovery_timeout.
        breaker._state = "half_open"

        app = FastAPI()
        app.include_router(get_health_router(spec_ready=lambda: True, breaker_registry=registry))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/ready")

        assert response.status_code == 200
        assert response.json() == {"status": "ready"}
    finally:
        get_settings.cache_clear()
