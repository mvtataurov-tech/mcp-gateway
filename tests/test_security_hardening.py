"""Блок 1 security-hardening: kty-фильтрация JWKS, ключ rate-limiter без
общего anonymous-бакета, агрегация circuit breaker'ов в /ready.

S1 — auth.py: явная проверка ``kty == "RSA"`` до парсинга JWK (algorithm confusion).
S2 — downstream.py/executor.py: цепочка ключа client_id → sub → ip:<addr>;
     UnidentifiableCallerError вместо общего бакета; IP из contextvar.
S3 — resilience.py/health.py: CircuitBreakerRegistry, /ready → 503 при open
     breaker'е без probe_due (K8s выводит pod из балансировки).
"""

import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_gateway import downstream
from mcp_gateway.auth import GatewayAuthProvider
from mcp_gateway.downstream import (
    UnidentifiableCallerError,
    make_service_client,
    resolve_caller_key,
)
from mcp_gateway.health import get_health_router
from mcp_gateway.ratelimit import RateLimitResult
from mcp_gateway.resilience import CircuitBreaker, CircuitBreakerRegistry
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import ServiceToken


# --- Фикстуры и заглушки --------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_client_ip() -> Iterator[None]:
    """Чистит contextvar IP клиента после каждого теста (без протечек)."""
    yield
    downstream.reset_current_client_ip(downstream.set_current_client_ip(None))


@dataclass
class FakeAccess:
    """Дакл-тип AccessToken из fastmcp-контекста."""

    token: str = "user-token"
    client_id: str = ""
    scopes: list[str] = field(default_factory=lambda: ["mcp.invoke"])
    claims: dict[str, Any] = field(default_factory=dict)


class RecordingLimiter:
    """Записывает subject'ы rate-limiter'а и отдаёт настраиваемый вердикт."""

    def __init__(self, allowed: bool = True) -> None:
        self.subjects: list[str] = []
        self._allowed = allowed

    async def check(self, subject: str) -> RateLimitResult:
        self.subjects.append(subject)
        return RateLimitResult(
            allowed=self._allowed,
            remaining=10 if self._allowed else 0,
            retry_after=30.0,
        )


class StubExchange:
    """Отдаёт предсказуемый сервисный токен."""

    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        return ServiceToken(access_token="svc-token", expires_at=time.time() + 300)


def _policy() -> ServicePolicy:
    return ServicePolicy(
        name="orders",
        base_url="http://orders.test",
        audience="orders-api",
        scopes_read=("orders.read",),
        scopes_write=("orders.write",),
    )


def _mock_client(
    monkeypatch: pytest.MonkeyPatch,
    access: Any,
    captured: list[httpx.Request],
    **client_kwargs: Any,
) -> httpx.AsyncClient:
    """Клиент с MockTransport; auth-hook не трогаем (он и тестируется)."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(downstream, "_current_access_token", lambda: access)
    client = make_service_client(_policy(), StubExchange(), **client_kwargs)  # type: ignore[arg-type]
    client._transport = httpx.MockTransport(handler)
    return client


# --- S1: kty-фильтрация JWKS (algorithm confusion) ------------------------------


async def _empty_jwks() -> dict[str, Any]:
    return {"keys": []}


def test_try_decode_skips_non_rsa_kty_before_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """kty ≠ RSA (или отсутствует) — JWK пропускается ДО вызова from_jwk."""
    provider = GatewayAuthProvider(jwks_fetcher=_empty_jwks)
    parsed: list[dict[str, Any]] = []

    def _spy(jwk: dict[str, Any]) -> Any:
        parsed.append(jwk)
        raise AssertionError("from_jwk не должен вызываться для non-RSA JWK")

    monkeypatch.setattr(pyjwt.algorithms.RSAAlgorithm, "from_jwk", staticmethod(_spy))

    assert provider._try_decode("token", {"kty": "EC", "crv": "P-256"}) is None
    assert provider._try_decode("token", {}) is None  # kty отсутствует — тоже пропуск
    assert parsed == []


async def test_verify_token_skips_ec_candidate(
    rsa_keypair: RSAPrivateKey, jwk: dict[str, Any]
) -> None:
    """Токен без kid: EC-ключ в JWKS пропускается, подпись подтверждает RSA."""
    token = pyjwt.encode(
        {"sub": "user-1", "exp": int(time.time()) + 300}, rsa_keypair, algorithm="RS256"
    )
    ec_jwk: dict[str, Any] = {"kty": "EC", "kid": "ec-1", "crv": "P-256", "x": "X", "y": "Y"}

    async def fetcher() -> dict[str, Any]:
        return {"keys": [ec_jwk, jwk]}  # EC первый — без фильтра парсился бы первым

    provider = GatewayAuthProvider(jwks_fetcher=fetcher)
    access = await provider.verify_token(token)
    assert access is not None
    assert access.claims["sub"] == "user-1"


# --- S2: ключ rate-limiter'а без anonymous-бакета -------------------------------


def test_resolve_caller_key_prefers_client_id() -> None:
    access = FakeAccess(client_id="agent-1", claims={"sub": "user-9"})
    assert resolve_caller_key(access) == "agent-1"


def test_resolve_caller_key_falls_back_to_sub() -> None:
    access = FakeAccess(client_id="", claims={"sub": "user-9"})
    assert resolve_caller_key(access) == "sub:user-9"


def test_resolve_caller_key_falls_back_to_ip() -> None:
    downstream.set_current_client_ip("10.1.2.3")
    # client_id="unknown" — placeholder из auth.py, считаем отсутствующим.
    access = FakeAccess(client_id="unknown", claims={})
    assert resolve_caller_key(access) == "ip:10.1.2.3"


def test_resolve_caller_key_none_without_identity() -> None:
    assert resolve_caller_key(FakeAccess()) is None


async def test_rate_limit_uses_sub_when_client_id_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Валидный JWT без client_id → ключ sub:<sub>, не общий anonymous."""
    limiter = RecordingLimiter()
    captured: list[httpx.Request] = []
    access = FakeAccess(client_id="", claims={"sub": "user-9"})
    client = _mock_client(monkeypatch, access, captured, rate_limiter=limiter)
    await client.get("/orders/1")
    assert limiter.subjects == ["sub:user-9"]


async def test_rate_limit_uses_ip_when_no_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """JWT без client_id/sub → ключ ip:<addr> из request-контекста."""
    downstream.set_current_client_ip("10.1.2.3")
    limiter = RecordingLimiter()
    captured: list[httpx.Request] = []
    access = FakeAccess(client_id="unknown", claims={})
    client = _mock_client(monkeypatch, access, captured, rate_limiter=limiter)
    await client.get("/orders/1")
    assert limiter.subjects == ["ip:10.1.2.3"]


async def test_unidentifiable_caller_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Валидный JWT без identity и без IP — отклоняем, а не общий бакет."""
    limiter = RecordingLimiter()
    captured: list[httpx.Request] = []
    client = _mock_client(monkeypatch, FakeAccess(), captured, rate_limiter=limiter)
    with pytest.raises(UnidentifiableCallerError):
        await client.get("/orders/1")
    assert limiter.subjects == []


async def test_passthrough_rate_limited_by_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auth выключен (нет контекста): passthrough лимитируется по ip:<addr>."""
    downstream.set_current_client_ip("10.9.8.7")
    limiter = RecordingLimiter()
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(downstream, "_current_access_token", lambda: None)
    client = make_service_client(_policy(), StubExchange(), rate_limiter=limiter)  # type: ignore[arg-type]
    client._transport = httpx.MockTransport(handler)
    await client.get("/orders/1")
    assert limiter.subjects == ["ip:10.9.8.7"]


async def test_passthrough_without_ip_skips_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Фоновая задача без request-контекста — не идентифицируема, лимит пропущен."""
    limiter = RecordingLimiter()
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(downstream, "_current_access_token", lambda: None)
    client = make_service_client(_policy(), StubExchange(), rate_limiter=limiter)  # type: ignore[arg-type]
    client._transport = httpx.MockTransport(handler)
    await client.get("/orders/1")
    assert limiter.subjects == []
    assert len(captured) == 1


# --- S3: CircuitBreakerRegistry + breaker-aware /ready --------------------------


async def _open_breaker(name: str = "svc", recovery_timeout: float = 300.0) -> CircuitBreaker:
    """Открывает breaker одной ошибкой (failure_threshold=1)."""
    breaker = CircuitBreaker(name=name, failure_threshold=1, recovery_timeout=recovery_timeout)

    async def failing() -> str:
        raise ConnectionError("downstream down")

    with pytest.raises(ConnectionError):
        await breaker.call(failing)
    return breaker


async def test_registry_reports_open_breaker() -> None:
    registry = CircuitBreakerRegistry()
    registry.register(CircuitBreaker(name="crm"))
    registry.register(await _open_breaker("billing"))
    assert registry.snapshot() == {"crm": "closed", "billing": "open"}
    assert registry.unhealthy_breakers() == ["billing"]
    assert not registry.is_healthy


async def test_probe_due_breaker_is_not_unhealthy() -> None:
    """Open дольше recovery-окна — pod можно вернуть в ротацию (self-probe)."""
    broken = await _open_breaker("orders", recovery_timeout=0.0)
    registry = CircuitBreakerRegistry()
    registry.register(broken)
    assert broken.probe_due
    assert registry.unhealthy_breakers() == []
    assert registry.is_healthy


def _router_app(registry: CircuitBreakerRegistry) -> TestClient:
    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True, breaker_registry=registry))
    return TestClient(app)


async def test_ready_503_when_breaker_open() -> None:
    """Open downstream-сервис → /ready 503 (K8s выводит pod из балансировки)."""
    registry = CircuitBreakerRegistry()
    registry.register(await _open_breaker("billing"))
    response = _router_app(registry).get("/ready")
    assert response.status_code == 503
    body: dict[str, Any] = response.json()
    assert body["status"] == "not_ready"
    assert "billing" in body["error"]


async def test_ready_200_when_all_breakers_closed() -> None:
    registry = CircuitBreakerRegistry()
    registry.register(CircuitBreaker(name="crm"))
    response = _router_app(registry).get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


async def test_ready_503_recovers_after_recovery_window() -> None:
    """Open + истёкшее окно (probe_due) → pod возвращается в ротацию."""
    registry = CircuitBreakerRegistry()
    registry.register(await _open_breaker("billing", recovery_timeout=0.0))
    response = _router_app(registry).get("/ready")
    assert response.status_code == 200
