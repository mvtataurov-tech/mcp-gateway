"""MetricsRegistry + метрики DownstreamExecutor (шаг 6)."""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from mcp_gateway import executor as executor_module
from mcp_gateway.executor import DownstreamExecutor, ExecutorContext
from mcp_gateway.metrics import MetricsRegistry, _label_key
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import ServiceToken, TokenExchangeError


def test_label_key_format() -> None:
    assert _label_key("requests_total", {}) == "requests_total"
    assert _label_key("requests_total", {"service": "billing"}) == "requests_total{service=billing}"


def test_counters_and_latency_snapshot() -> None:
    registry = MetricsRegistry()
    registry.incr("requests_total", service="billing")
    registry.incr("requests_total", service="billing")
    registry.observe_latency("latency_seconds", 0.2, service="billing")
    registry.observe_latency("latency_seconds", 0.5, service="billing")

    snapshot = registry.snapshot()
    assert snapshot["counters"]["requests_total{service=billing}"] == 2
    latency = snapshot["latency_seconds"]["latency_seconds{service=billing}"]
    assert latency["count"] == 2
    assert latency["sum"] == pytest.approx(0.7)
    assert latency["max"] == pytest.approx(0.5)


def test_gauge_section_merged() -> None:
    registry = MetricsRegistry()
    registry.register_gauge("circuit_breaker", lambda: {"billing": "closed"})
    snapshot = registry.snapshot()
    assert snapshot["gauges"]["circuit_breaker"] == {"billing": "closed"}


def _policy() -> ServicePolicy:
    return ServicePolicy(
        name="billing",
        base_url="http://billing.test",
        audience="api://billing",
        scopes_read=("billing.read",),
        scopes_write=("billing.write",),
    )


@dataclass
class _StubAccess:
    token: str = "user-token"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["billing.read"])
    claims: dict[str, Any] = field(default_factory=dict)


class _OkExchange:
    # FIX: сигнатура отстала от TokenExchangeClient.get_service_token —
    # executor передаёт tenant=..., без параметра TypeError.
    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        return ServiceToken(access_token="svc-token", expires_at=time.time() + 300)


class _FailingExchange:
    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        raise TokenExchangeError("IdP отклонил обмен", status_code=400)


def _executor(
    exchange: Any,
    handler: Callable[[httpx.Request], Awaitable[httpx.Response]],
    registry: MetricsRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> DownstreamExecutor:
    captured: list[httpx.Request] = []

    async def recording(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return await handler(request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(recording), base_url="http://billing.test"
    )
    monkeypatch.setattr(
        executor_module, "current_executor_context", lambda: ExecutorContext(token="user-token")
    )
    return DownstreamExecutor(_policy(), exchange, metrics=registry, client=client)


async def test_executor_counts_success(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    registry = MetricsRegistry()
    executor = _executor(_OkExchange(), handler, registry, monkeypatch)
    await executor.call("GET", "/customers")

    snapshot = registry.snapshot()
    assert snapshot["counters"]["requests_total{service=billing}"] == 1
    assert snapshot["counters"]["token_exchange_total{service=billing}"] == 1
    assert "errors_total{service=billing}" not in snapshot["counters"]
    assert snapshot["gauges"]["circuit_breaker"] == {"billing": "closed"}


async def test_executor_counts_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "bad"})

    registry = MetricsRegistry()
    executor = _executor(_OkExchange(), handler, registry, monkeypatch)
    await executor.call("GET", "/customers")

    snapshot = registry.snapshot()
    assert snapshot["counters"]["errors_total{service=billing}"] == 1


async def test_executor_counts_exchange_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    registry = MetricsRegistry()
    executor = _executor(_FailingExchange(), handler, registry, monkeypatch)
    with pytest.raises(TokenExchangeError):
        await executor.call("GET", "/customers")

    snapshot = registry.snapshot()
    assert snapshot["counters"]["token_exchange_errors_total{service=billing}"] == 1
    assert snapshot["counters"]["errors_total{service=billing}"] == 1
    # До downstream дело не дошло, но латентность вызова учтена.
    # FIX: ключ латентности — prometheus-style с лейблом (как у counters),
    # голого ключа "latency_seconds" в snapshot не бывает.
    assert "latency_seconds{service=billing}" in snapshot["latency_seconds"]
