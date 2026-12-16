"""Тесты исправлений повторного аудита (audit2-1 … audit2-15)."""

import asyncio
import json
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from fastmcp import FastMCP
from pydantic import ValidationError

from mcp_gateway import downstream
from mcp_gateway.auth import (
    AuthFailureLimiter,
    AuthRateLimitedError,
    AuthUnavailableError,
    GatewayAuthProvider,
)
from mcp_gateway.backends import RedisTokenCache
from mcp_gateway.config import Settings, get_settings
from mcp_gateway.errors import gateway_error_to_dict
from mcp_gateway.executor import DownstreamExecutor
from mcp_gateway.health import get_health_router
from mcp_gateway.index import build_index
from mcp_gateway.meta_limit import MetaToolRateLimitMiddleware
from mcp_gateway.meta_tools import register_meta_tools
from mcp_gateway.ratelimit import RateLimiter
from mcp_gateway.resilience import (
    BreakerAsyncClient,
    CircuitBreaker,
    CircuitBreakerRegistry,
    CircuitOpenError,
)
from mcp_gateway.resp_client import RespClient, RespReader
from mcp_gateway.service_policy import ServicePolicy


def _settings(**kwargs: Any) -> Settings:
    """Settings без .env/окружения: auth выключен, чтобы не требовать JWKS."""
    kwargs.setdefault("auth_enabled", False)
    return Settings(_env_file=None, **kwargs)  # type: ignore[call-arg]


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- audit2-1: RESP-клиент и отмена -------------------------------------------------


async def _fake_redis(delay_key: bytes = b"k1", delay: float = 0.3) -> tuple[Any, int]:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        buf = b""
        while True:
            data = await r.read(1024)
            if not data:
                break
            buf += data
            while buf:
                parts = buf.split(b"\r\n")
                n = int(parts[0][1:])
                need = 1 + 2 * n
                if len(parts) - 1 < need:
                    break
                args = [parts[2 + 2 * i] for i in range(n)]
                buf = buf[sum(len(p) + 2 for p in parts[:need]) :]
                key = args[1]
                if key == delay_key:
                    await asyncio.sleep(delay)
                val = b"value-of-" + key
                w.write(b"$%d\r\n%s\r\n" % (len(val), val))
                await w.drain()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def test_resp_cancel_does_not_leak_reply_to_next_command() -> None:
    srv, port = await _fake_redis()
    client = RespClient.from_url(f"redis://127.0.0.1:{port}")
    try:
        task = asyncio.create_task(client.get("k1"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.4)  # ответ на k1 успел бы прийти в сокет
        assert await client.get("k2") == b"value-of-k2"
    finally:
        await client.aclose()
        srv.close()


async def test_resp_parallel_cancellations_keep_replies_consistent() -> None:
    srv, port = await _fake_redis(delay=0.05)
    client = RespClient.from_url(f"redis://127.0.0.1:{port}", timeout=2)
    try:
        tasks = [asyncio.create_task(client.get("k1")) for _ in range(5)]
        await asyncio.sleep(0.02)
        for t in tasks[::2]:
            t.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for res in results:
            assert isinstance(res, (asyncio.CancelledError, bytes))
            if isinstance(res, bytes):
                assert res == b"value-of-k1"
        assert await client.get("k9") == b"value-of-k9"
    finally:
        await client.aclose()
        srv.close()


async def test_resp_lock_wait_is_bounded() -> None:
    srv, port = await _fake_redis(delay=0.5)
    client = RespClient.from_url(f"redis://127.0.0.1:{port}", timeout=2)
    client._lock_timeout = 0.05  # потолок ожидания лока (по умолчанию 3 × timeout)
    try:
        slow = asyncio.create_task(client.get("k1"))
        await asyncio.sleep(0.02)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await client.get("k2")
        assert time.monotonic() - started < 0.4
        assert await slow == b"value-of-k1"  # медленная команда не пострадала
    finally:
        await client.aclose()
        srv.close()


async def test_resp_reader_rejects_huge_bulk_and_deep_nesting() -> None:
    reader = asyncio.StreamReader()
    reader.feed_data(b"$99999999999\r\n")
    with pytest.raises(ConnectionError):
        await RespReader(reader).read_reply()
    reader = asyncio.StreamReader()
    reader.feed_data(b"*1\r\n" * 20)
    with pytest.raises(ConnectionError):
        await RespReader(reader).read_reply()


class _DictRedis:
    """Минимальная заглушка RespClient для RedisTokenCache."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> bytes | None:
        value = self.data.get(key)
        return value.encode() if value is not None else None

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        return int(self.data.pop(key, None) is not None)


async def test_redis_token_cache_binds_value_to_key() -> None:
    fake = _DictRedis()
    cache = RedisTokenCache(client=fake)
    await cache.set("alice", "token-a", 60)
    await cache.set("bob", "token-b", 60)
    assert await cache.get("alice") == "token-a"
    # Подмена/рассинхронизация: под ключом bob лежит запись alice → промах.
    fake.data["mcp-gw:tx:bob"] = fake.data["mcp-gw:tx:alice"]
    assert await cache.get("bob") is None
    # Запись старого формата (без envelope) не принимается.
    fake.data["mcp-gw:tx:carol"] = "raw-token"
    assert await cache.get("carol") is None


# --- audit2-2: token exchange не настроен -------------------------------------------


def _access() -> Any:
    return SimpleNamespace(token="t", client_id="c", claims={}, scopes=[])


async def test_missing_token_exchange_is_controlled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(downstream, "_current_access_token", _access)
    policy = ServicePolicy(name="s", base_url="http://s.test", audience="a")
    client = downstream.make_service_client(policy, None)
    with pytest.raises(downstream.TokenExchangeNotConfiguredError) as info:
        await client.get("/x")
    payload = gateway_error_to_dict(info.value)
    assert payload is not None and payload["error"] == "token_exchange_not_configured"


async def test_executor_without_exchange_raises_controlled_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = ServicePolicy(name="s", base_url="http://s.test", audience="a")
    executor = DownstreamExecutor(policy, None, require_auth=True)
    from mcp_gateway import executor as executor_mod

    monkeypatch.setattr(
        executor_mod,
        "current_executor_context",
        lambda: executor_mod.ExecutorContext(token="t", client_id="c", scopes=(), claims={}),
    )
    with pytest.raises(downstream.TokenExchangeNotConfiguredError):
        await executor.call("GET", "/x")
    await executor.aclose()


# --- audit2-3: breaker вокруг HTTP-вызова ------------------------------------------


@respx.mock
async def test_http_5xx_opens_service_breaker_and_registry() -> None:
    registry = CircuitBreakerRegistry()
    breaker = CircuitBreaker(name="svc", failure_threshold=3, recovery_timeout=60)
    registry.register(breaker)
    route = respx.get("http://svc.test/x").mock(return_value=httpx.Response(503))
    async with BreakerAsyncClient(base_url="http://svc.test", breaker=breaker) as client:
        for _ in range(3):
            assert (await client.get("/x")).status_code == 503  # ответ возвращается как есть
        with pytest.raises(CircuitOpenError):
            await client.get("/x")
    assert route.call_count == 3
    assert registry.open_breakers() == ["svc"]


@respx.mock
async def test_http_4xx_does_not_open_breaker() -> None:
    breaker = CircuitBreaker(name="svc", failure_threshold=2)
    respx.get("http://svc.test/x").mock(return_value=httpx.Response(404))
    async with BreakerAsyncClient(base_url="http://svc.test", breaker=breaker) as client:
        for _ in range(5):
            assert (await client.get("/x")).status_code == 404
    assert breaker.state == "closed"


@respx.mock
async def test_http_timeout_counts_as_failure() -> None:
    breaker = CircuitBreaker(name="svc", failure_threshold=2)
    respx.get("http://svc.test/x").mock(side_effect=httpx.ConnectTimeout("boom"))
    async with BreakerAsyncClient(base_url="http://svc.test", breaker=breaker) as client:
        for _ in range(2):
            with pytest.raises(httpx.ConnectTimeout):
                await client.get("/x")
    assert breaker.state == "open"


@respx.mock
async def test_concurrent_calls_and_half_open_single_probe_with_cancellations() -> None:
    breaker = CircuitBreaker(name="svc", failure_threshold=2, recovery_timeout=0.05)
    gate = asyncio.Event()
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            return httpx.Response(503)
        await gate.wait()
        return httpx.Response(200)

    respx.get("http://svc.test/x").mock(side_effect=handler)
    async with BreakerAsyncClient(base_url="http://svc.test", breaker=breaker) as client:
        await client.get("/x")
        await client.get("/x")
        assert breaker.state == "open"
        await asyncio.sleep(0.07)
        tasks = [asyncio.create_task(client.get("/x")) for _ in range(10)]
        await asyncio.sleep(0.02)
        gate.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        ok = [r for r in results if isinstance(r, httpx.Response)]
        rejected = [r for r in results if isinstance(r, CircuitOpenError)]
        assert len(ok) == 1 and len(rejected) == 9  # ровно один probe
        assert breaker.state == "closed"


@respx.mock
async def test_cancelled_probe_does_not_wedge_breaker() -> None:
    breaker = CircuitBreaker(name="svc", failure_threshold=1, recovery_timeout=0.02)
    hang = asyncio.Event()
    mode = {"fail": True}

    async def handler(request: httpx.Request) -> httpx.Response:
        if mode["fail"]:
            return httpx.Response(503)
        await hang.wait()
        return httpx.Response(200)

    respx.get("http://svc.test/x").mock(side_effect=handler)
    async with BreakerAsyncClient(base_url="http://svc.test", breaker=breaker) as client:
        await client.get("/x")
        await asyncio.sleep(0.04)
        mode["fail"] = False
        probe = asyncio.create_task(client.get("/x"))
        await asyncio.sleep(0.02)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        mode["fail"] = True
        mode["fail"] = False
        hang.set()
        assert (await client.get("/x")).status_code == 200  # новый probe допустим
        assert breaker.state == "closed"


@respx.mock
async def test_executor_http_breaker_registered_and_opens() -> None:
    registry = CircuitBreakerRegistry()
    policy = ServicePolicy(
        name="svc", base_url="http://svc.test", audience="a", cb_failure_threshold=2
    )
    respx.get("http://svc.test/x").mock(return_value=httpx.Response(502))
    executor = DownstreamExecutor(
        policy,
        None,
        breaker_registry=registry,
        client=httpx.AsyncClient(base_url="http://svc.test"),
    )
    for _ in range(2):
        assert (await executor.call("GET", "/x")).status_code == 502
    with pytest.raises(CircuitOpenError):
        await executor.call("GET", "/x")
    assert registry.open_breakers() == ["svc:http"]
    await executor.aclose()


# --- audit2-4 / audit2-6: JWKS, typ, sub, лимит неуспешных попыток -------------------


async def test_jwks_outage_cold_start_raises_unavailable(make_token: Callable[..., str]) -> None:
    async def fetch() -> dict[str, Any]:
        raise httpx.ConnectError("idp down")

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )
    with pytest.raises(AuthUnavailableError):
        await provider.verify_token(make_token())
    response = provider._on_auth_error(None, AuthUnavailableError("x"))
    assert response.status_code == 503


async def test_invalid_token_with_healthy_jwks_is_none(jwks: dict[str, Any]) -> None:
    async def fetch() -> dict[str, Any]:
        return jwks

    provider = GatewayAuthProvider(jwks_fetcher=fetch, audience="mcp-gateway")
    assert await provider.verify_token("not-a-jwt") is None


async def test_unknown_kid_does_not_try_all_keys(
    jwks: dict[str, Any], make_token: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fetch() -> dict[str, Any]:
        return {"keys": jwks["keys"] * 8}

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )
    attempts = 0
    original = provider._try_decode

    def counting(token: str, entry: Any) -> Any:
        nonlocal attempts
        attempts += 1
        return original(token, entry)

    monkeypatch.setattr(provider, "_try_decode", counting)
    import jwt as pyjwt

    forged = pyjwt.encode({"exp": int(time.time()) + 60}, "k" * 32, "HS256", {"kid": "nope"})
    assert await provider.verify_token(forged) is None
    assert attempts == 0
    nokid = pyjwt.encode({"exp": int(time.time()) + 60}, "k" * 32, "HS256")
    assert await provider.verify_token(nokid) is None
    assert 0 < attempts <= 5


async def test_required_typ_and_sub(
    jwks: dict[str, Any], make_token: Callable[..., str], rsa_keypair: Any
) -> None:
    import jwt as pyjwt

    async def fetch() -> dict[str, Any]:
        return jwks

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch,
        audience="mcp-gateway",
        issuer_url="https://idp.test",
        required_typ="at+jwt",
        require_sub=True,
    )
    base = {
        "iss": "https://idp.test",
        "aud": "mcp-gateway",
        "exp": int(time.time()) + 60,
        "sub": "u",
    }
    kid = jwks["keys"][0]["kid"]

    def enc(claims: dict[str, Any], typ: str) -> str:
        return pyjwt.encode(claims, rsa_keypair, "RS256", {"kid": kid, "typ": typ})

    assert await provider.verify_token(enc(base, "at+jwt")) is not None
    assert await provider.verify_token(enc(base, "JWT")) is None
    no_sub = {k: v for k, v in base.items() if k != "sub"}
    assert await provider.verify_token(enc(no_sub, "at+jwt")) is None


def test_auth_failure_limiter_window() -> None:
    limiter = AuthFailureLimiter(limit=3, window_seconds=60)
    for _ in range(3):
        assert limiter.blocked_for("ip:1.1.1.1") == 0
        limiter.record_failure("ip:1.1.1.1")
    assert limiter.blocked_for("ip:1.1.1.1") > 0
    assert limiter.blocked_for("ip:2.2.2.2") == 0
    assert AuthFailureLimiter(limit=0, window_seconds=60).blocked_for("x") == 0


async def test_provider_blocks_ip_after_failures(jwks: dict[str, Any]) -> None:
    async def fetch() -> dict[str, Any]:
        return jwks

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", fail_limit=2, fail_window=60
    )
    token = downstream.set_current_client_ip("203.0.113.9")
    try:
        assert await provider.verify_token("garbage") is None
        assert await provider.verify_token("garbage") is None
        with pytest.raises(AuthRateLimitedError):
            await provider.verify_token("garbage")
        assert provider._on_auth_error(None, AuthRateLimitedError(5)).status_code == 429
    finally:
        downstream.reset_current_client_ip(token)


# --- audit2-5: /ready ---------------------------------------------------------------


def _ready_client(registry: CircuitBreakerRegistry, **kwargs: Any) -> TestClient:
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(
        get_health_router(spec_ready=lambda: True, breaker_registry=registry, **kwargs)
    )
    return TestClient(app)


async def _open(name: str) -> CircuitBreaker:
    breaker = CircuitBreaker(name=name, failure_threshold=1, recovery_timeout=60)

    async def boom() -> None:
        raise httpx.ConnectError("x")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(boom)
    assert breaker.state == "open"
    return breaker


async def test_ready_503_when_breaker_open_and_degraded_for_optional() -> None:
    registry = CircuitBreakerRegistry()
    registry.register(await _open("billing"))
    assert _ready_client(registry).get("/ready").status_code == 503
    # billing не обязателен → под остаётся в балансировке, но помечен degraded.
    response = _ready_client(registry, required_services={"orders"}).get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "degraded": ["billing"]}
    # обязательный сервис открыт → 503.
    assert _ready_client(registry, required_services={"billing"}).get("/ready").status_code == 503


def test_ready_hides_exception_text_when_not_verbose(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_gateway import health

    async def failing_probe() -> None:
        raise RuntimeError("secret-host.internal:6379 refused")

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(
        health.get_health_router(
            spec_ready=lambda: True, jwks_probe=failing_probe, verbose_errors=False
        )
    )
    body = TestClient(app).get("/ready").json()
    assert body == {"status": "not_ready", "error": "jwks_unavailable"}


# --- audit2-7: ограничение размера ответа сгенерированных tools ---------------------


@respx.mock
async def test_generated_tool_client_caps_response_size() -> None:
    respx.get("http://svc.test/big").mock(return_value=httpx.Response(200, content=b"x" * 5000))
    async with BreakerAsyncClient(base_url="http://svc.test", max_response_bytes=1000) as client:
        response = await client.get("/big")
    assert response.status_code == 413
    assert response.json()["error"] == "response_too_large"


@respx.mock
async def test_generated_tool_client_passes_small_response() -> None:
    respx.get("http://svc.test/ok").mock(return_value=httpx.Response(200, json={"a": 1}))
    async with BreakerAsyncClient(base_url="http://svc.test", max_response_bytes=1000) as client:
        response = await client.get("/ok")
    assert response.json() == {"a": 1}


# --- audit2-8: https и allowlist ----------------------------------------------------


def test_http_idp_urls_rejected_but_localhost_allowed() -> None:
    with pytest.raises(ValidationError):
        _settings(token_exchange_url="http://idp.example/token")
    _settings(token_exchange_url="http://localhost:8080/token")
    _settings(token_exchange_url="http://idp.example/token", allow_insecure_urls=True)


def test_allowed_hosts_enforced_for_legacy_and_services() -> None:
    from mcp_gateway.server import _enforce_allowed_host

    settings = _settings(allowed_hosts="api.internal, svc.internal")
    assert settings.allowed_hosts == ["api.internal", "svc.internal"]
    _enforce_allowed_host("https://api.internal/v1", settings, "legacy")
    with pytest.raises(ValueError):
        _enforce_allowed_host("https://evil.example/v1", settings, "legacy")


async def test_legacy_base_url_overrides_spec_servers(
    fixture_spec: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_gateway import server as server_mod

    captured: list[ServicePolicy] = []
    real = server_mod.make_service_client  # type: ignore[attr-defined]

    def spy(policy: ServicePolicy, *args: Any, **kwargs: Any) -> httpx.AsyncClient:
        captured.append(policy)
        return real(policy, *args, **kwargs)

    monkeypatch.setattr(server_mod, "make_service_client", spy)
    spec = dict(fixture_spec)
    spec["servers"] = [{"url": "https://from-spec.example"}]
    settings = _settings(
        legacy_base_url="https://configured.example", legacy_audience="api://legacy"
    )
    exchange = SimpleNamespace(cache=None)
    await server_mod.create_server(spec=spec, settings=settings, token_exchange=exchange)  # type: ignore[arg-type]
    assert captured and captured[0].base_url == "https://configured.example"


# --- audit2-9: header/cookie, коллизии ----------------------------------------------


def _tools_for(
    operation: dict[str, Any], handler: Callable[[httpx.Request], httpx.Response]
) -> Any:
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {"/items/{id}": {"get": operation}},
    }
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.internal.example"
    )
    return register_meta_tools(FastMCP("t"), operations=build_index(spec), client=client)


async def test_header_param_is_sent_and_sanitized() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    tools = _tools_for(
        {
            "operationId": "getItem",
            "parameters": [
                {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                {"name": "X-Api-Version", "in": "header", "required": True},
            ],
            "responses": {"200": {"description": "ok"}},
        },
        handler,
    )
    result = await tools.invoke("getItem", {"id": "1", "X-Api-Version": "2"})
    assert result["status_code"] == 200
    assert seen[0].headers["X-Api-Version"] == "2"
    missing = await tools.invoke("getItem", {"id": "1"})
    assert missing["error"] == "missing_required_params"
    injected = await tools.invoke("getItem", {"id": "1", "X-Api-Version": "2\r\nX-Evil: 1"})
    assert injected["error"] == "invalid_header_param"
    assert len(seen) == 1


async def test_same_name_path_and_query_requires_qualified_keys() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    tools = _tools_for(
        {
            "operationId": "getItem",
            "parameters": [
                {"name": "id", "in": "path", "required": True},
                {"name": "id", "in": "query"},
            ],
            "responses": {"200": {"description": "ok"}},
        },
        handler,
    )
    ambiguous = await tools.invoke("getItem", {"id": "1"})
    assert ambiguous["error"] == "ambiguous_parameter"
    result = await tools.invoke("getItem", {"path.id": "7", "query.id": "9"})
    assert result["status_code"] == 200
    assert seen[0].url.path == "/items/7" and seen[0].url.params["id"] == "9"


async def test_cookie_param_rejected() -> None:
    tools = _tools_for(
        {
            "operationId": "getItem",
            "parameters": [
                {"name": "id", "in": "path", "required": True},
                {"name": "sid", "in": "cookie"},
            ],
            "responses": {"200": {"description": "ok"}},
        },
        lambda r: httpx.Response(200, json={}),
    )
    result = await tools.invoke("getItem", {"id": "1", "sid": "x"})
    assert result["error"] == "unsupported_parameter_location"


# --- audit2-10: docs --------------------------------------------------------------


def test_docs_disabled_by_default_and_enabled_on_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_gateway.server import create_app

    from .conftest import SPEC_PATH

    monkeypatch.setenv("MCP_OPENAPI_SPEC_PATH", str(SPEC_PATH))
    off = TestClient(create_app())
    assert off.get("/docs").status_code == 404
    assert off.get("/openapi.json").status_code == 404
    monkeypatch.setenv("MCP_ENABLE_DOCS", "true")
    get_settings.cache_clear()
    on = TestClient(create_app())
    assert on.get("/openapi.json").status_code == 200


# --- audit2-13: повтор монтирования ------------------------------------------------


async def test_retry_mount_loop_stops_when_all_mounted() -> None:
    from mcp_gateway.server import _retry_mount_loop

    remaining = [2, 1, 0]
    calls = 0

    async def retry() -> int:
        nonlocal calls
        calls += 1
        return remaining.pop(0)

    await asyncio.wait_for(_retry_mount_loop(retry, base_delay=0.001, max_delay=0.002), 2)
    assert calls == 3


async def test_mount_services_collects_failed_policies() -> None:
    from mcp_gateway.services_server import mount_services

    policy = ServicePolicy(name="svc", base_url="http://svc.test", audience="a")
    failed: list[ServicePolicy] = []
    with respx.mock:
        respx.route().mock(return_value=httpx.Response(503))
        mounted = await mount_services(FastMCP("root"), [policy], failed=failed)
    assert mounted == [] and failed == [policy]


# --- audit2-14: лимит для meta-tools --------------------------------------------------


async def test_meta_tools_without_downstream_are_rate_limited() -> None:
    limiter = RateLimiter(limit=2, window_seconds=60.0)
    mcp = FastMCP("t")

    @mcp.tool
    def search_operations(q: str) -> str:
        return q

    mcp.add_middleware(MetaToolRateLimitMiddleware(limiter))
    token = downstream.set_current_client_ip("198.51.100.4")
    try:
        from fastmcp import Client

        async with Client(mcp) as client:
            await client.call_tool("search_operations", {"q": "a"})
            await client.call_tool("search_operations", {"q": "b"})
            with pytest.raises(Exception, match="(?i)rate|limit|лимит|retry"):
                await client.call_tool("search_operations", {"q": "c"})
    finally:
        downstream.reset_current_client_ip(token)


# --- audit2-15: нет assert-инвариантов в рабочем коде --------------------------------


def test_no_assert_statements_in_src() -> None:
    import ast
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "src" / "mcp_gateway"
    offenders = [
        f"{path.name}:{node.lineno}"
        for path in root.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Assert)
    ]
    assert offenders == []


def test_json_dumps_envelope_is_compact() -> None:
    # Формат envelope кэша токенов стабилен (используется в docs/state-backends.md).
    assert json.dumps({"k": "a", "v": "b"}, separators=(",", ":")) == '{"k":"a","v":"b"}'


# --- Интеграция: redis-бэкенд поднимается без AttributeError -------------------------


def test_create_app_with_redis_rate_limit_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_gateway.server import create_app

    from .conftest import SPEC_PATH

    monkeypatch.setenv("MCP_OPENAPI_SPEC_PATH", str(SPEC_PATH))
    monkeypatch.setenv("MCP_RATE_LIMIT_BACKEND", "redis")
    monkeypatch.setenv("MCP_REDIS_URL", "redis://127.0.0.1:1/0")
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200  # liveness не зависит от Redis
        ready = client.get("/ready")
        assert ready.status_code == 503  # Redis недоступен → not ready, без AttributeError
        assert ready.json()["status"] == "not_ready"
