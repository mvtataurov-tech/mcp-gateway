"""Тесты health-эндпоинтов /health и /ready.

/health — чистый liveness (Redis никогда). /ready проверяет Redis только
когда какой-то backend=redis (TOKEN_CACHE_BACKEND или RATE_LIMIT_BACKEND);
в baseline memory/local Redis не требуется. Спека — фикстура, JWKS-probe
и кэш проверок — юнит-тесты фабрики роутера.

Redis-проба идёт через свой RESP-клиент: в тестах патчится фабрика
``RespClient.from_url`` внутри модуля health (пакет ``redis`` больше не нужен).
"""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_gateway.config import Settings, get_settings
from mcp_gateway.health import get_health_router
from mcp_gateway.server import create_app
from tests.conftest import SPEC_PATH

REDIS_URL = "redis://localhost:6379/0"


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Спека берётся из локального файла фикстур; сбрасываем lru_cache."""
    monkeypatch.setenv("MCP_OPENAPI_SPEC_PATH", str(SPEC_PATH))
    # FIX: тесты health не про Bearer; сервер стартует без JWKS-URL,
    # что валидатор Settings допускает только при явном dev-mode.
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


class FakeRedis:
    """Заглушка RespClient с успешным ping."""

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


class FailingRedis(FakeRedis):
    """Заглушка RespClient, который падает на ping."""

    async def ping(self) -> bool:
        raise ConnectionError("connection refused")


def _patch_resp_client(monkeypatch: pytest.MonkeyPatch, client_stub: Any) -> None:
    """health._check_redis создаёт клиент через RespClient.from_url — патчим фабрику."""

    class StubRespClient:
        @staticmethod
        def from_url(url: str) -> Any:
            return client_stub

    monkeypatch.setattr("mcp_gateway.health.RespClient", StubRespClient)


def test_health_check(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_check_no_redis(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Baseline memory/local/off: redis_url=None — Redis не проверяется.
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.redis_url = None
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)

    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_check_with_redis_ok(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Redis обязателен для readiness только при backend=redis.
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.token_cache_backend = "redis"
        settings.redis_url = REDIS_URL
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)
    _patch_resp_client(monkeypatch, FakeRedis())

    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_check_with_redis_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.token_cache_backend = "redis"
        settings.redis_url = REDIS_URL
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)
    _patch_resp_client(monkeypatch, FailingRedis())

    response = client.get("/ready")
    # FIX(N1): not_ready → HTTP 503 (K8s httpGet-проба видит статус-код).
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert "connection refused" in body["error"]


def test_readiness_not_ready_when_spec_broken(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Спека не загрузилась → сервер жив (meta-tools), но not ready."""

    def broken_app() -> TestClient:
        # Пересоздаём приложение с падающим загрузчиком спеки.
        monkeypatch.setattr(
            "mcp_gateway.server.load_spec",
            lambda settings: (_ for _ in ()).throw(ValueError("спека сломана")),
        )
        return TestClient(create_app())

    response = broken_app().get("/ready")
    # FIX(N1): сломанная спека → not_ready → HTTP 503.
    assert response.status_code == 503
    body: dict[str, Any] = response.json()
    assert body["status"] == "not_ready"
    assert "спека" in body["error"].lower()


# --- JWKS-probe и кэш проверок (шаг 7): юнит-тесты фабрики роутера ------------


def _router_app(probe: Any, ttl: float = 10.0) -> TestClient:
    app = FastAPI()
    app.include_router(
        get_health_router(spec_ready=lambda: True, jwks_probe=probe, checks_cache_ttl=ttl)
    )
    return TestClient(app)


def test_ready_jwks_probe_ok() -> None:
    async def probe() -> None:
        return None

    response = _router_app(probe).get("/ready")
    assert response.json() == {"status": "ready"}


def test_ready_jwks_probe_failure_is_not_ready() -> None:
    async def probe() -> None:
        raise ConnectionError("idp unreachable")

    body = _router_app(probe).get("/ready").json()
    assert body["status"] == "not_ready"
    assert body["error"].startswith("jwks:")
    assert "idp unreachable" in body["error"]


def test_ready_checks_cached_within_ttl() -> None:
    """Два /ready подряд → probe вызван один раз (кэш на TTL)."""
    calls = {"count": 0}

    async def probe() -> None:
        calls["count"] += 1

    test_client = _router_app(probe, ttl=60.0)
    first = test_client.get("/ready")
    second = test_client.get("/ready")

    assert first.json() == second.json() == {"status": "ready"}
    assert calls["count"] == 1
