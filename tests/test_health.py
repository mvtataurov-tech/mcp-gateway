"""Тесты health-эндпоинтов /health и /ready (Redis мокается)."""

import pytest
from fastapi.testclient import TestClient

from mcp_gateway.config import Settings, get_settings
from mcp_gateway.server import create_app

REDIS_URL = "redis://localhost:6379/0"


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings() требует MCP_OPENAPI_SPEC_URL; сбрасываем lru_cache между тестами."""
    monkeypatch.setenv("MCP_OPENAPI_SPEC_URL", "http://spec.internal/openapi.json")
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


class FakeRedis:
    """Заглушка redis.asyncio.Redis с успешным ping."""

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


class FailingRedis(FakeRedis):
    """Заглушка Redis, который падает на ping."""

    async def ping(self) -> bool:
        raise ConnectionError("connection refused")


def test_health_check(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_check_no_redis(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Мокаем настройки, чтобы redis_url был None.
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.redis_url = None
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)

    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_check_with_redis_ok(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.redis_url = REDIS_URL
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)
    # redis.from_url — синхронная фабрика; патчим её в модуле redis.asyncio.
    monkeypatch.setattr("redis.asyncio.from_url", lambda url: FakeRedis())

    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_check_with_redis_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.redis_url = REDIS_URL
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)
    monkeypatch.setattr("redis.asyncio.from_url", lambda url: FailingRedis())

    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_ready"
    assert "connection refused" in body["error"]
