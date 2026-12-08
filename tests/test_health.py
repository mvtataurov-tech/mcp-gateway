"""Тесты health-эндпоинтов /health и /ready (Redis мокается)."""

from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_gateway.config import Settings
from mcp_gateway.health import create_health_app
from mcp_gateway.server import create_app

SPEC_URL = "http://spec.internal/openapi.json"
REDIS_URL = "redis://localhost:6379/0"


@pytest.fixture()
def settings() -> Settings:
    return Settings(openapi_spec_url=SPEC_URL)


async def _get(app: object, path: str) -> httpx.Response:
    """Выполняет GET-запрос к ASGI-приложению без запуска lifespan."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


async def test_health_returns_ok(settings: Settings) -> None:
    response = await _get(create_health_app(settings), "/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_without_redis_is_ready(settings: Settings) -> None:
    # redis_url=None — Redis не настроен, проверять нечего.
    response = await _get(create_health_app(settings), "/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


async def test_ready_with_redis_ok(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.redis_url = REDIS_URL
    ping_mock = AsyncMock()
    monkeypatch.setattr("mcp_gateway.health.ping_redis", ping_mock)

    response = await _get(create_health_app(settings), "/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    ping_mock.assert_awaited_once_with(REDIS_URL)


async def test_ready_with_redis_down(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.redis_url = REDIS_URL

    async def failing_ping(redis_url: str) -> None:
        raise ConnectionError("connection refused")

    monkeypatch.setattr("mcp_gateway.health.ping_redis", failing_ping)

    response = await _get(create_health_app(settings), "/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert "connection refused" in body["error"]


async def test_health_via_main_app(settings: Settings) -> None:
    # /health должен отвечать и внутри корневого приложения с MCP.
    response = await _get(create_app(settings), "/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
