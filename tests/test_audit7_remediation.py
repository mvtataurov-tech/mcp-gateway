"""Тесты исправлений седьмого аудита."""

import asyncio
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_gateway.auth import JwksCache
from mcp_gateway.health import get_health_router
from mcp_gateway.resilience import CircuitBreaker, CircuitBreakerRegistry
from mcp_gateway.resp_client import RedisEndpoint, RespClient
from mcp_gateway.server import _MaxBodyMiddleware


def test_redis_url_credentials_are_decoded() -> None:
    endpoint = RedisEndpoint.from_url("redis://us%40er:p%40ss%3A%2F@h:6380/2")
    assert endpoint.username == "us@er"
    assert endpoint.password == "p@ss:/"
    assert endpoint.port == 6380 and endpoint.db == 2


def test_redis_url_without_credentials() -> None:
    endpoint = RedisEndpoint.from_url("redis://h")
    assert endpoint.username is None and endpoint.password is None


async def test_resp_protocol_error_drops_connection_and_no_desync() -> None:
    connections = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        if connections == 1:
            await reader.read(4096)
            writer.write(b"$abc\r\n:7\r\n")  # битый кадр + хвост
            await writer.drain()
        while await reader.read(4096):
            writer.write(b":9\r\n")
            await writer.drain()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = RespClient.from_url(f"redis://127.0.0.1:{port}")
    try:
        with pytest.raises(ConnectionError):
            await client.incr("a")
        assert not client._is_open()
        assert await client.incr("b") == 9  # а не чужой хвост 7
    finally:
        await client.aclose()
        server.close()


async def test_resp_error_reply_keeps_connection_semantics() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.read(4096):
            writer.write(b"-ERR boom\r\n")
            await writer.drain()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = RespClient.from_url(f"redis://127.0.0.1:{port}")
    try:
        from mcp_gateway.resp_client import RespError

        with pytest.raises(RespError):
            await client.incr("a")
    finally:
        await client.aclose()
        server.close()


async def test_empty_jwks_document_does_not_wipe_cache() -> None:
    docs: list[dict[str, Any]] = [{"keys": [{"kty": "oct", "kid": "k1"}]}, {}, {"keys": []}]

    async def fetch() -> dict[str, Any]:
        return docs.pop(0)

    cache = JwksCache(fetch, ttl_seconds=0.0)
    assert len(await cache.keys()) == 1
    cache._expires_at = 0.0
    assert len(await cache.keys()) == 1  # пустой {} не затёр кэш
    cache._expires_at = 0.0
    assert len(await cache.keys()) == 1  # и {"keys": []} тоже
    cache._expires_at = 0.0
    docs.append({"keys": [{"kty": "oct", "kid": "k2"}, {"kty": "oct", "kid": "k3"}]})
    assert len(await cache.keys()) == 2  # валидный документ применяется


async def test_empty_jwks_on_cold_start_is_applied() -> None:
    async def fetch() -> dict[str, Any]:
        return {"keys": []}

    cache = JwksCache(fetch, ttl_seconds=300)
    assert await cache.keys() == []


async def _open(name: str) -> CircuitBreaker:
    import httpx

    breaker = CircuitBreaker(name=name, failure_threshold=1, recovery_timeout=60.0)

    async def boom() -> None:
        raise httpx.ConnectError("x")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(boom)
    return breaker


async def test_ready_hides_service_names_when_not_verbose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_gateway.config import get_settings

    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()
    registry = CircuitBreakerRegistry()
    registry.register(await _open("billing"))
    app = FastAPI()
    app.include_router(
        get_health_router(
            spec_ready=lambda: True,
            breaker_registry=registry,
            checks_cache_ttl=0,
            verbose_errors=False,
        )
    )
    response = TestClient(app).get("/ready")
    assert response.status_code == 503
    assert "billing" not in response.text

    app2 = FastAPI()
    app2.include_router(
        get_health_router(
            spec_ready=lambda: True,
            breaker_registry=registry,
            checks_cache_ttl=0,
            required_services={"orders"},
            verbose_errors=False,
        )
    )
    optional = TestClient(app2).get("/ready")
    assert optional.status_code == 200
    assert "billing" not in optional.text


def test_body_limit_exception_after_overflow_is_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    app = FastAPI()

    @app.post("/boom")
    async def boom(request_body: dict[str, Any]) -> None:
        return None

    async def raising(scope: Any, receive: Any, send: Any) -> None:
        while True:
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body"):
                raise RuntimeError("closed")

    wrapped = _MaxBodyMiddleware(raising, max_bytes=10)
    client = TestClient(wrapped)  # type: ignore[arg-type]
    with caplog.at_level("WARNING"):
        response = client.post("/x", content=iter([b"x" * 8, b"y" * 8]))
    assert response.status_code == 413
    assert time.monotonic() > 0
    assert any("превысило лимит" in r.message for r in caplog.records)


def test_auth_failure_limiter_evicts_least_recently_active(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_gateway import auth

    monkeypatch.setattr(auth, "_AUTH_LIMITER_MAX_KEYS", 2)
    limiter = auth.AuthFailureLimiter(limit=5, window_seconds=60)
    limiter.record_failure("a")
    limiter.record_failure("b")
    limiter.record_failure("a")  # a активен
    limiter.record_failure("c")  # вытесняется b, а не a
    assert "a" in limiter._state and "b" not in limiter._state


def test_real_app_streaming_overflow_returns_413_without_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from mcp_gateway.config import get_settings
    from mcp_gateway.server import create_app

    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()

    def chunks() -> Any:
        for _ in range(40):
            yield b"x" * 65536

    with TestClient(create_app()) as client, caplog.at_level("ERROR"):
        response = client.post(
            "/mcp",
            content=chunks(),
            headers={
                "content-type": "application/json",
                "accept": "application/json, text/event-stream",
            },
        )
        assert client.get("/health").status_code == 200
    assert response.status_code == 413
    assert not [r for r in caplog.records if r.exc_info]
