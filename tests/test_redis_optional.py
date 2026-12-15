"""Redis-free baseline (дополнение к неделе 2): старт и /ready без Redis,
tool call + token exchange, backend=none, изоляция пользователей в кэше,
fail-fast и отсутствие silent fallback, per-pod лимиты, breaker и гигиена логов.

Пункты ТЗ шага I: 1–11 (п.12 — tests/test_helm_render.py).
Redis-проба /ready идёт через свой RESP-клиент: патчится ``RespClient.from_url``
в модуле health (пакет ``redis`` из зависимостей убран).
"""

import asyncio
import base64
import json
import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp import FastMCP
from pydantic import ValidationError

from mcp_gateway import executor as executor_module
from mcp_gateway.backends import (
    MemoryTTLCache,
    NoopTokenCache,
    RedisTokenCache,
    build_token_cache,
)
from mcp_gateway.billing_tools import register_billing_tools
from mcp_gateway.config import Settings, get_settings
from mcp_gateway.executor import ExecutorContext
from mcp_gateway.metrics import MetricsRegistry
from mcp_gateway.ratelimit import RateLimiter
from mcp_gateway.resilience import CircuitBreaker, CircuitOpenError
from mcp_gateway.server import create_app
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import TokenExchangeClient
from tests.conftest import SPEC_PATH

CLIENT_SECRET = "s3cret-fixture"  # фикстура теста, не секрет


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_OPENAPI_SPEC_PATH", str(SPEC_PATH))
    # FIX: тесты стартуют сервер без JWKS-URL — валидатор Settings
    # допускает это только при явном dev-mode.
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    monkeypatch.delenv("MCP_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    get_settings.cache_clear()


class FailingRedis:
    """Заглушка RespClient, которая падает на ping."""

    async def ping(self) -> bool:
        raise ConnectionError("connection refused")

    async def aclose(self) -> None:
        return None


def _patch_health_resp_client(monkeypatch: pytest.MonkeyPatch, factory: Any) -> None:
    """Подменяем RespClient в модуле health (фабрика from_url → factory(url))."""

    class StubRespClient:
        @staticmethod
        def from_url(url: str) -> Any:
            return factory(url)

    monkeypatch.setattr("mcp_gateway.health.RespClient", StubRespClient)


def _billing_policy() -> ServicePolicy:
    return ServicePolicy(
        name="billing",
        base_url="http://billing.test",
        audience="api://billing",
        scopes_read=("billing.read",),
        scopes_write=("billing.write",),
    )


def _exchange_stand(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cache: Any | None = None,
    subject: str = "user-A",
) -> SimpleNamespace:
    """Стенд без Redis: настоящий TokenExchangeClient (mock IdP) + mock billing."""
    idp_calls = {"n": 0}

    def idp_handler(request: httpx.Request) -> httpx.Response:
        idp_calls["n"] += 1
        form = dict(httpx.QueryParams(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": f"svc::{form['subject_token']}",
                "expires_in": 300,
            },
        )

    exchange = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret=CLIENT_SECRET,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(idp_handler)),
        cache=cache if cache is not None else MemoryTTLCache(),
    )

    downstream: list[httpx.Request] = []

    def billing_handler(request: httpx.Request) -> httpx.Response:
        downstream.append(request)
        return httpx.Response(200, json=[{"customer_id": "c-1"}])

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(billing_handler), base_url="http://billing.test"
    )
    monkeypatch.setattr(
        executor_module,
        "current_executor_context",
        lambda: ExecutorContext(
            token=subject,
            client_id="agent-1",
            scopes=["billing.read"],
            claims={"tenant_id": "t-7"},
        ),
    )
    metrics = MetricsRegistry()
    mcp = FastMCP("test-gw")
    tools = register_billing_tools(
        mcp,
        policies=[_billing_policy()],
        token_exchange=exchange,
        rate_limiter_factory=lambda policy: RateLimiter(limit=100, window_seconds=60.0),
        metrics=metrics,
        client=client,
    )
    assert tools is not None
    return SimpleNamespace(tools=tools, idp=idp_calls, downstream=downstream, metrics=metrics)


# --- 1–2. Старт и /ready без Redis ----------------------------------------------------------


def test_start_without_redis_url() -> None:
    """Пункт 1: memory/local/off, REDIS_URL не задан — стартуем."""
    settings = get_settings()
    assert settings.redis_url is None
    assert settings.token_cache_backend == "memory"
    assert settings.rate_limit_backend == "local"
    app = create_app()
    response = TestClient(app).get("/health")
    assert response.json() == {"status": "ok"}


def test_ready_true_without_redis_in_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пункт 2: /ready=true без Redis; RESP-клиент вообще не должен создаваться."""
    app = create_app()

    def boom(url: str) -> Any:
        raise AssertionError("Redis проверен без backend=redis")

    _patch_health_resp_client(monkeypatch, boom)
    body = TestClient(app).get("/ready").json()
    assert body == {"status": "ready"}


# --- 3. Tool call + token exchange без Redis ---------------------------------------------------


async def test_tool_call_and_exchange_without_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand = _exchange_stand(monkeypatch)
    result = await stand.tools["find_customer_by_identifier"]("a@example.com")

    assert result["total"] == 1
    # Вниз ушёл обменный токен (не passthrough входящего).
    assert stand.downstream[0].headers["Authorization"] == "Bearer svc::user-A"
    assert stand.idp["n"] == 1
    snapshot = stand.metrics.snapshot()
    assert snapshot["counters"].get("token_exchange_total{service=billing}") == 1


# --- 5. backend=none: exchange на каждый вызов ---------------------------------------------------


async def test_backend_none_exchanges_every_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stand = _exchange_stand(monkeypatch, cache=NoopTokenCache())
    await stand.tools["find_customer_by_identifier"]("a@example.com")
    await stand.tools["find_customer_by_identifier"]("a@example.com")
    # Кэша нет — IdP дёрнут дважды (видно и в token_exchange_total).
    assert stand.idp["n"] == 2


# --- 6. Разные пользователи не получают токены друг друга ------------------------------------------


def _jwt_like(sub: str) -> str:
    """JWT-подобная строка с payload.sub (без подписи — ключ кэша её не верифицирует)."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).rstrip(b"=")
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).rstrip(b"=")
    return f"{header.decode()}.{payload.decode()}.sig"


async def test_memory_cache_isolates_users(monkeypatch: pytest.MonkeyPatch) -> None:
    stand = _exchange_stand(monkeypatch, cache=MemoryTTLCache())

    async def call_as(subject: str) -> None:
        monkeypatch.setattr(
            executor_module,
            "current_executor_context",
            lambda: ExecutorContext(
                token=subject, client_id="agent-1", scopes=["billing.read"], claims={}
            ),
        )
        await stand.tools["find_customer_by_identifier"]("x@example.com")

    await call_as(_jwt_like("user-1"))
    await call_as(_jwt_like("user-2"))
    await call_as(_jwt_like("user-1"))  # hit кэша: sub тот же

    assert stand.idp["n"] == 2
    auth = [req.headers["Authorization"] for req in stand.downstream]
    assert auth[0] != auth[1]  # токены не перемешались
    assert auth[2] == auth[0]  # user-1 получил свой токен из кэша


# --- 7. backend=redis без REDIS_URL — fail fast ------------------------------------------------------


def test_redis_backend_without_url_fail_fast() -> None:
    # FIX: auth_enabled=False — иначе валидатор _validate_auth_jwks падает
    # раньше redis-валидатора, и match="REDIS_URL" не срабатывает.
    with pytest.raises(ValidationError, match="REDIS_URL"):
        Settings(_env_file=None, auth_enabled=False, token_cache_backend="redis")  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="REDIS_URL"):
        Settings(_env_file=None, auth_enabled=False, rate_limit_backend="redis")  # type: ignore[call-arg]


# --- 8. backend=redis + Redis down → /ready=false, нет silent fallback ---------------------------------


def test_ready_false_when_redis_backend_and_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def mock_settings() -> Settings:
        settings = get_settings()
        settings.token_cache_backend = "redis"
        settings.redis_url = "redis://localhost:6379/0"
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)
    _patch_health_resp_client(monkeypatch, lambda url: FailingRedis())

    body = TestClient(create_app()).get("/ready").json()
    assert body["status"] == "not_ready"
    assert body["error"].startswith("redis:")
    assert "connection refused" in body["error"]


def test_no_silent_fallback_to_memory() -> None:
    """backend=redis → RedisTokenCache; фабрика не понижает backend."""
    settings = Settings.model_construct(
        token_cache_backend="redis",
        redis_url="redis://localhost:6379/0",
        rate_limit_backend="local",
    )
    assert isinstance(build_token_cache(settings), RedisTokenCache)


# --- 9. Local rate limit срабатывает per pod -------------------------------------------------------------


async def test_local_rate_limit_per_pod() -> None:
    pod_a = RateLimiter(limit=1, window_seconds=60.0)  # реплика 1
    pod_b = RateLimiter(limit=1, window_seconds=60.0)  # реплика 2
    assert (await pod_a.check("agent-1")).allowed is True
    assert (await pod_a.check("agent-1")).allowed is False
    # У второй pod'а свой bucket: effective global ≈ local × replicas.
    assert (await pod_b.check("agent-1")).allowed is True


# --- 10. Circuit breaker local открывается/закрывается ------------------------------------------------------


async def test_circuit_breaker_local_opens_and_closes() -> None:
    breaker = CircuitBreaker(name="billing", failure_threshold=2, recovery_timeout=0.05)
    calls = {"n": 0}

    async def failing() -> str:
        calls["n"] += 1
        raise httpx.ConnectError("downstream down")

    for _ in range(2):
        with pytest.raises(httpx.ConnectError):
            await breaker.call(failing)
    assert breaker.state == "open"

    # Открытый breaker не дёргает fn вообще.
    with pytest.raises(CircuitOpenError):
        await breaker.call(failing)
    assert calls["n"] == 2

    await asyncio.sleep(0.06)  # recovery_timeout истёк → half-open probe

    async def ok() -> str:
        return "ok"

    assert await breaker.call(ok) == "ok"
    assert breaker.state == "closed"


def test_circuit_breaker_backend_default_local() -> None:
    assert get_settings().circuit_breaker_backend == "local"


# --- 11. Логи не содержат токены/Authorization/client secret -------------------------------------------------


async def test_logs_have_no_tokens_or_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stand = _exchange_stand(monkeypatch, subject="user-subject-XYZ")
    with caplog.at_level(logging.INFO):
        await stand.tools["find_customer_by_identifier"]("a@example.com")

    text = caplog.text
    assert "Bearer " not in text  # ни exchange-, ни downstream-токена
    assert CLIENT_SECRET not in text  # client secret gateway'а
    assert "user-subject-XYZ" not in text  # subject-токен пользователя
