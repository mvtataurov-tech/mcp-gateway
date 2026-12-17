"""Тесты исправлений: валидация tenant_id, пустой scope, слияние hint, лимиты пула httpx.

Помимо юнит-тестов четырёх фиксов здесь же:
  * гонки: параллельный single-flight обмена токена, CircuitBreaker.call()
    под конкурентной нагрузкой и отмена задач;
  * безопасность: подделка X-Forwarded-For, токены с будущим nbf,
    client_id со спецсимволами, инъекции в tenant_id;
  * интеграция: RATE_LIMIT_BACKEND=redis без AttributeError, загрузка спеки по
    URL не блокирует /health, /ready → 503 при открытом breaker.
"""

import asyncio
import base64
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from starlette.requests import Request

from mcp_gateway import downstream
from mcp_gateway import server as gateway_server
from mcp_gateway.auth import GatewayAuthProvider
from mcp_gateway.backends import MemoryTTLCache, RedisRateLimiter, build_rate_limiter_backend
from mcp_gateway.config import Settings
from mcp_gateway.downstream import (
    InvalidTenantError,
    make_service_client,
    parse_tenant,
    resolve_caller_key,
)
from mcp_gateway.errors import gateway_error_to_dict
from mcp_gateway.health import get_health_router
from mcp_gateway.resilience import CircuitBreaker, CircuitBreakerRegistry, CircuitOpenError
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.services_server import load_policy_spec
from mcp_gateway.shaping import shape_payload
from mcp_gateway.token_exchange import (
    ServiceToken,
    TokenExchangeClient,
    TokenExchangeError,
)

TOKEN_URL = "https://idp.test/token"


def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, auth_enabled=False, **kw)  # type: ignore[call-arg]


def _jwt(claims: dict[str, Any]) -> str:
    """Неподписанный JWT-образный токен: для identity в ключе кэша подпись не нужна."""

    def enc(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


def _idp_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"access_token": "svc-token", "expires_in": 300})


def _exchange_client(cache: Any = None) -> TokenExchangeClient:
    return TokenExchangeClient(
        token_url=TOKEN_URL, client_id="gw", client_secret="secret", cache=cache
    )


# =====================================================================================
# 1. Валидация tenant_id
# =====================================================================================


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ([], None),
        ({}, None),
        (0, None),
        ("acme", "acme"),
        ("  acme  ", "acme"),
        (42, "42"),
        ("тенант-1", "тенант-1"),
    ],
)
def test_parse_tenant_accepts_str_and_int(raw: Any, expected: str | None) -> None:
    assert parse_tenant(raw, "orders") == expected


@pytest.mark.parametrize(
    "raw",
    [
        ["admin", "user"],
        {"role": "admin"},
        True,
        3.14,
        b"bytes",
        "a" * 129,
        "ten\nant",
        "ten\x00ant",
        "ten\x7fant",
    ],
)
def test_parse_tenant_rejects_non_scalar_and_unsafe(raw: Any) -> None:
    with pytest.raises(InvalidTenantError):
        parse_tenant(raw, "orders")


def test_invalid_tenant_error_maps_to_error_dict() -> None:
    payload = gateway_error_to_dict(InvalidTenantError("orders", "причина"))
    assert payload is not None
    assert payload["error"] == "invalid_tenant"
    assert "orders" in payload["message"]


@dataclass
class _Access:
    token: str = "user-token"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["mcp.invoke"])
    claims: dict[str, Any] = field(default_factory=dict)


class _StubExchange:
    def __init__(self) -> None:
        self.tenants: list[str | None] = []

    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        self.tenants.append(tenant)
        return ServiceToken(access_token="svc", expires_at=time.time() + 300)


def _orders_policy() -> ServicePolicy:
    return ServicePolicy(
        name="orders",
        base_url="http://orders.test",
        audience="orders-api",
        scopes_read=("orders.read",),
        scopes_write=("orders.write",),
    )


def _hook_client(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any], exchange: _StubExchange
) -> httpx.AsyncClient:
    monkeypatch.setattr(downstream, "_current_access_token", lambda: _Access(claims=claims))
    client = make_service_client(_orders_policy(), exchange)  # type: ignore[arg-type]
    client._transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    return client


async def test_hook_passes_string_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = _StubExchange()
    client = _hook_client(monkeypatch, {"tenant_id": "acme"}, exchange)
    assert (await client.get("/x")).status_code == 200
    assert exchange.tenants == ["acme"]


@pytest.mark.parametrize("bad", [["admin", "user"], {"role": "admin"}, True])
async def test_hook_rejects_structured_tenant_before_exchange(
    monkeypatch: pytest.MonkeyPatch, bad: Any
) -> None:
    exchange = _StubExchange()
    client = _hook_client(monkeypatch, {"tenant_id": bad}, exchange)
    with pytest.raises(InvalidTenantError):
        await client.get("/x")
    assert exchange.tenants == []  # до IdP дело не дошло


# =====================================================================================
# 2. Пустой scope не отправляется
# =====================================================================================


@respx.mock
async def test_empty_scopes_omit_scope_param() -> None:
    route = respx.post(TOKEN_URL).mock(side_effect=_idp_ok)
    client = _exchange_client()
    await client.get_service_token(_jwt({"sub": "u"}), "orders-api", [])
    body = route.calls.last.request.content.decode()
    assert "scope=" not in body
    assert "audience=orders-api" in body


@respx.mock
async def test_blank_scope_entries_are_dropped() -> None:
    route = respx.post(TOKEN_URL).mock(side_effect=_idp_ok)
    await _exchange_client().get_service_token(_jwt({"sub": "u"}), "orders-api", ["", ""])
    assert "scope=" not in route.calls.last.request.content.decode()


@respx.mock
async def test_nonempty_scopes_still_sent() -> None:
    route = respx.post(TOKEN_URL).mock(side_effect=_idp_ok)
    await _exchange_client().get_service_token(
        _jwt({"sub": "u"}), "orders-api", ["orders.read", "orders.write"]
    )
    assert "scope=orders.read+orders.write" in route.calls.last.request.content.decode()


# =====================================================================================
# 3. Слияние hint
# =====================================================================================


def _big_items(n: int = 30) -> list[dict[str, int]]:
    return [{"id": i} for i in range(n)]


def test_wrapper_hint_merges_with_downstream_hint() -> None:
    out = shape_payload({"items": _big_items(), "hint": "используйте cursor=abc"}, limit=5)
    assert out["truncated"] is True
    assert len(out["items"]) == 5
    assert "Показаны первые 5 из 30" in out["hint"]
    assert "используйте cursor=abc" in out["hint"]


def test_gateway_hint_alone_when_no_downstream_hint() -> None:
    out = shape_payload({"items": _big_items()}, limit=5)
    assert out["hint"].startswith("Показаны первые 5 из 30")
    assert "Подсказка сервиса" not in out["hint"]


def test_downstream_hint_untouched_without_truncation() -> None:
    out = shape_payload({"items": _big_items(3), "hint": "от сервиса"}, limit=5)
    assert out["hint"] == "от сервиса"


def test_non_string_downstream_hint_preserved_separately() -> None:
    out = shape_payload({"items": _big_items(), "hint": {"next": "x"}}, limit=5)
    assert out["service_hint"] == {"next": "x"}
    assert isinstance(out["hint"], str)


def test_identical_hints_not_duplicated() -> None:
    first = shape_payload({"items": _big_items()}, limit=5)["hint"]
    out = shape_payload({"items": _big_items(), "hint": first}, limit=5)
    assert out["hint"] == first


# =====================================================================================
# 4. Настраиваемые httpx.Limits
# =====================================================================================


def test_default_limits_match_httpx_defaults() -> None:
    limits = _settings().http_limits()
    assert (limits.max_connections, limits.max_keepalive_connections) == (100, 20)


def test_limits_from_settings() -> None:
    limits = _settings(
        http_max_connections=500, http_max_keepalive_connections=50, http_keepalive_expiry=10.0
    ).http_limits()
    assert limits.max_connections == 500
    assert limits.max_keepalive_connections == 50
    assert limits.keepalive_expiry == 10.0


def test_limits_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_HTTP_MAX_CONNECTIONS", "300")
    monkeypatch.setenv("MCP_HTTP_MAX_KEEPALIVE_CONNECTIONS", "30")
    settings = _settings()
    assert settings.http_max_connections == 300
    assert settings.http_max_keepalive_connections == 30


def test_keepalive_cannot_exceed_max_connections() -> None:
    with pytest.raises(ValueError, match="KEEPALIVE"):
        _settings(http_max_connections=10, http_max_keepalive_connections=20)


@pytest.mark.parametrize("value", [0, -1])
def test_max_connections_must_be_positive(value: int) -> None:
    with pytest.raises(ValueError):
        _settings(http_max_connections=value)


def _pool_size(client: httpx.AsyncClient) -> int:
    return int(client._transport._pool._max_connections)  # type: ignore[attr-defined]


def test_make_service_client_applies_limits() -> None:
    client = make_service_client(
        _orders_policy(), limits=httpx.Limits(max_connections=321, max_keepalive_connections=7)
    )
    assert _pool_size(client) == 321


def test_make_service_client_default_limits_unchanged() -> None:
    client = make_service_client(_orders_policy())
    assert _pool_size(client) == 100


def test_token_exchange_client_applies_limits() -> None:
    client = TokenExchangeClient(
        token_url=TOKEN_URL,
        client_id="gw",
        client_secret="s",
        limits=httpx.Limits(max_connections=77, max_keepalive_connections=5),
    )
    assert _pool_size(client._client) == 77


def test_server_http_client_factory_applies_limits() -> None:
    client = gateway_server._make_http_client(
        "http://svc.test", 5.0, httpx.Limits(max_connections=12, max_keepalive_connections=2)
    )
    assert _pool_size(client) == 12
    assert _pool_size(gateway_server._make_http_client(None, 5.0)) == 100


# =====================================================================================
# Гонки: single-flight обмена, CircuitBreaker.call(), отмена задач
# =====================================================================================


@respx.mock
async def test_concurrent_stale_cache_triggers_single_idp_call() -> None:
    """100 параллельных вызовов при протухшей записи → один обмен у IdP."""
    cache = MemoryTTLCache()
    client = _exchange_client(cache)
    subject = _jwt({"sub": "user-1"})

    async def slow_idp(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return _idp_ok(request)

    route = respx.post(TOKEN_URL).mock(side_effect=slow_idp)
    results = await asyncio.gather(
        *(client.get_service_token(subject, "orders-api", ["orders.read"]) for _ in range(100))
    )
    assert route.call_count == 1
    assert {r.access_token for r in results} == {"svc-token"}


@respx.mock
async def test_cancelling_one_waiter_does_not_break_others() -> None:
    client = _exchange_client()
    subject = _jwt({"sub": "user-2"})
    release = asyncio.Event()

    async def gated(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return _idp_ok(request)

    route = respx.post(TOKEN_URL).mock(side_effect=gated)
    tasks = [
        asyncio.create_task(client.get_service_token(subject, "orders-api", ["orders.read"]))
        for _ in range(5)
    ]
    await asyncio.sleep(0.02)
    tasks[0].cancel()
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert all(isinstance(r, ServiceToken) for r in results[1:])
    assert route.call_count == 1


@respx.mock
async def test_idp_error_delivered_to_all_waiters_and_inflight_cleared() -> None:
    client = _exchange_client()
    subject = _jwt({"sub": "user-3"})

    async def failing(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return httpx.Response(400, json={"error": "invalid_scope"})

    route = respx.post(TOKEN_URL).mock(side_effect=failing)
    results = await asyncio.gather(
        *(client.get_service_token(subject, "orders-api", ["x"]) for _ in range(10)),
        return_exceptions=True,
    )
    assert all(isinstance(r, TokenExchangeError) for r in results)
    assert route.call_count == 1
    assert client._inflight == {}


async def test_breaker_parallel_failures_then_fast_fail() -> None:
    breaker = CircuitBreaker(failure_threshold=3, recovery_timeout=60, name="idp")
    calls = 0

    async def boom() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        raise httpx.ConnectError("down")

    first = await asyncio.gather(*(breaker.call(boom) for _ in range(10)), return_exceptions=True)
    assert breaker.state == "open"
    assert any(isinstance(r, httpx.ConnectError) for r in first)
    before = calls
    with pytest.raises(CircuitOpenError):
        await breaker.call(boom)
    assert calls == before  # открытый breaker до fn не доходит


async def test_breaker_cancelled_calls_are_not_failures() -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=60, name="svc")

    async def hang() -> str:
        await asyncio.sleep(30)
        return "never"

    tasks = [asyncio.create_task(breaker.call(hang)) for _ in range(10)]
    await asyncio.sleep(0.02)
    for t in tasks:
        t.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    assert breaker.state == "closed"  # отмена ≠ отказ downstream

    async def ok() -> str:
        return "ok"

    assert await breaker.call(ok) == "ok"


async def test_breaker_around_exchange_with_cancellation() -> None:
    """Breaker вокруг get_service_token: отмена части вызовов не открывает breaker."""
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=60, name="exchange")
    with respx.mock:
        release = asyncio.Event()

        async def gated(request: httpx.Request) -> httpx.Response:
            await release.wait()
            return _idp_ok(request)

        respx.post(TOKEN_URL).mock(side_effect=gated)
        client = _exchange_client()
        subject = _jwt({"sub": "user-4"})
        tasks = [
            asyncio.create_task(
                breaker.call(lambda: client.get_service_token(subject, "orders-api", ["r"]))
            )
            for _ in range(8)
        ]
        await asyncio.sleep(0.02)
        for t in tasks[:4]:
            t.cancel()
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert sum(isinstance(r, asyncio.CancelledError) for r in results) == 4
    assert sum(isinstance(r, ServiceToken) for r in results) == 4
    assert breaker.state == "closed"


# =====================================================================================
# Безопасность: XFF, nbf, client_id со спецсимволами, инъекции в tenant
# =====================================================================================


def _req(headers: dict[str, str], host: str = "10.0.0.1") -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (host, 1234),
    }
    return Request(scope)


@pytest.mark.parametrize(
    "xff",
    [
        "6.6.6.6, 1.2.3.4",
        "127.0.0.1, 1.2.3.4",
        "not-an-ip, 1.2.3.4",
    ],
)
def test_spoofed_xff_never_returns_client_controlled_left_entry(xff: str) -> None:
    settings = _settings(trust_proxy_headers=True, trusted_proxies=["10.0.0.0/8"])
    ip = gateway_server._extract_client_ip(_req({"X-Forwarded-For": xff}), settings)
    assert ip not in {"6.6.6.6", "127.0.0.1", "not-an-ip"}


def test_xff_rightmost_untrusted_hop_is_the_client() -> None:
    """Левые элементы XFF задаёт клиент; «клиент» — первый недоверенный справа."""
    settings = _settings(trust_proxy_headers=True, trusted_proxies=["10.0.0.0/8"])
    req = _req({"X-Forwarded-For": "1.2.3.4, 6.6.6.6, 10.0.0.2"})
    assert gateway_server._extract_client_ip(req, settings) == "6.6.6.6"


def test_xff_from_untrusted_peer_is_ignored() -> None:
    settings = _settings(trust_proxy_headers=True, trusted_proxies=["10.0.0.0/8"])
    req = _req({"X-Forwarded-For": "1.1.1.1", "X-Real-IP": "2.2.2.2"}, host="203.0.113.7")
    assert gateway_server._extract_client_ip(req, settings) == "203.0.113.7"


def test_xff_ignored_when_proxy_trust_disabled() -> None:
    settings = _settings(trust_proxy_headers=False)
    req = _req({"X-Forwarded-For": "1.1.1.1"}, host="203.0.113.7")
    assert gateway_server._extract_client_ip(req, settings) == "203.0.113.7"


async def test_future_nbf_token_rejected(
    jwks: dict[str, Any], make_token: Callable[..., str]
) -> None:
    async def fetch() -> dict[str, Any]:
        return jwks

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )
    assert await provider.verify_token(make_token({"nbf": int(time.time()) + 3600})) is None
    assert await provider.verify_token(make_token({"nbf": int(time.time()) - 60})) is not None


@pytest.mark.parametrize(
    "client_id",
    [
        "agent:1/../../admin",
        "a b\tc",
        "a\r\nb",
        "agent;DROP TABLE",
        "агент-💥",
        "*",
        "{}",
        "x" * 500,
    ],
)
def test_caller_key_keeps_special_client_ids_distinct(client_id: str) -> None:
    key = resolve_caller_key(_Access(client_id=client_id))
    assert key == client_id  # бинарно-безопасный ключ, без искажений
    assert key != resolve_caller_key(_Access(client_id=client_id + "!"))


@pytest.mark.parametrize("spoof", ["ip:1.2.3.4", "IP:1.2.3.4", "sub:alice", "Sub:alice", "cid:x"])
def test_client_id_cannot_impersonate_reserved_buckets(spoof: str) -> None:
    key = resolve_caller_key(_Access(client_id=spoof))
    assert key is not None
    assert key.startswith("cid:")  # хэшируется, в чужой бакет не попадает
    assert key != spoof


@respx.mock
async def test_tenant_namespaces_cache_key_and_injection_rejected() -> None:
    """Разные tenant → разные записи кэша; «структурный» tenant не доходит до ключа."""
    route = respx.post(TOKEN_URL).mock(side_effect=_idp_ok)
    client = _exchange_client(MemoryTTLCache())
    subject = _jwt({"sub": "u"})
    await client.get_service_token(subject, "orders-api", ["r"], tenant="a")
    await client.get_service_token(subject, "orders-api", ["r"], tenant="b")
    await client.get_service_token(subject, "orders-api", ["r"], tenant="a")
    assert route.call_count == 2
    with pytest.raises(InvalidTenantError):
        parse_tenant({"role": "admin"}, "orders")


# =====================================================================================
# Интеграция: redis rate limiter, spec URL vs /health, /ready при открытом breaker
# =====================================================================================


def test_redis_rate_limit_backend_builds_without_attribute_error() -> None:
    settings = _settings(rate_limit_backend="redis", redis_url="redis://localhost:6379/0")
    limiter = build_rate_limiter_backend(settings)
    assert isinstance(limiter, RedisRateLimiter)
    assert limiter.redis_client is not None  # .redis_client нужен /ready


async def test_redis_rate_limiter_allow_with_injected_client() -> None:
    class Fake:
        def __init__(self) -> None:
            self.count = 0

        async def eval(self, script: str, numkeys: int, *args: object) -> int:
            self.count += 1
            return self.count

    limiter = RedisRateLimiter(client=Fake())
    decisions = [await limiter.allow("k", 2, 60.0) for _ in range(3)]
    assert [d.allowed for d in decisions] == [True, True, False]


@respx.mock
async def test_spec_url_loading_does_not_block_health() -> None:
    release = asyncio.Event()
    started = asyncio.Event()

    async def gated(request: httpx.Request) -> httpx.Response:
        started.set()
        await release.wait()
        return httpx.Response(200, json={"openapi": "3.0.3", "info": {}, "paths": {}})

    respx.get("http://spec.test/openapi.json").mock(side_effect=gated)
    policy = ServicePolicy(
        name="orders",
        base_url="http://orders.test",
        audience="orders-api",
        spec_url="http://spec.test/openapi.json",
    )
    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True))
    loader = asyncio.create_task(load_policy_spec(policy))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as http:
        response = await asyncio.wait_for(http.get("/health"), timeout=1.0)
    assert response.status_code == 200
    assert not loader.done()  # спека всё ещё грузится

    release.set()
    spec = await asyncio.wait_for(loader, timeout=2.0)
    assert spec is not None and spec["openapi"] == "3.0.3"


async def test_ready_returns_503_when_breaker_open_and_health_stays_ok() -> None:
    breaker = CircuitBreaker(name="orders:http", failure_threshold=1, recovery_timeout=60)

    async def boom() -> None:
        raise httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(boom)
    registry = CircuitBreakerRegistry()
    registry.register(breaker)

    app = FastAPI()
    app.include_router(get_health_router(spec_ready=lambda: True, breaker_registry=registry))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as http:
        ready = await http.get("/ready")
        health = await http.get("/health")
    assert ready.status_code == 503
    assert ready.json()["status"] == "not_ready"
    assert health.status_code == 200  # liveness не зависит от breaker'а
