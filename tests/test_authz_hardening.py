"""Итерация 2 (шаги 1–4): required scopes вызова tools, expose_destructive
в route maps, per-service rate limit и новые поля политик."""

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp.server.providers.openapi import MCPType

from mcp_gateway import downstream
from mcp_gateway.downstream import InsufficientScopesError, make_service_client
from mcp_gateway.ratelimit import RateLimiter
from mcp_gateway.route_maps import build_service_route_maps
from mcp_gateway.service_policy import ServicePolicy, load_service_policies
from mcp_gateway.token_exchange import ServiceToken

# --- helpers ----------------------------------------------------------------


@dataclass
class FakeAccess:
    """Дакл-тип AccessToken из fastmcp-контекста."""

    token: str = "user-token"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["mcp.invoke"])
    claims: dict[str, Any] = field(default_factory=dict)


class StubExchange:
    """Записывает вызовы обмена и отдаёт предсказуемый токен."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []

    async def get_service_token(
        self,
        subject_token: str,
        audience: str,
        scopes: Any,
        *,
        tenant: str | None = None,
    ) -> ServiceToken:
        self.calls.append((subject_token, audience, tuple(scopes)))
        return ServiceToken(access_token="svc-token", expires_at=time.time() + 300)


def _policy(**overrides: Any) -> ServicePolicy:
    defaults: dict[str, Any] = {
        "name": "billing",
        "base_url": "http://billing.test",
        "audience": "api://billing",
        "scopes_read": ("billing.read",),
        "scopes_write": ("billing.write",),
    }
    defaults.update(overrides)
    return ServicePolicy(**defaults)


def _mock_client(
    exchange: StubExchange,
    monkeypatch: pytest.MonkeyPatch,
    captured: list[httpx.Request],
    access: FakeAccess | None = None,
    **client_kwargs: Any,
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        downstream, "_current_access_token", lambda: access if access is not None else FakeAccess()
    )
    client = make_service_client(_policy(), exchange, **client_kwargs)  # type: ignore[arg-type]
    client._transport = httpx.MockTransport(handler)
    return client


def _excluded_methods(maps: list[Any]) -> set[str]:
    """Методы, покрытые EXCLUDE-правилами с явным methods-списком."""
    out: set[str] = set()
    for route_map in maps:
        methods = getattr(route_map, "methods", None)
        if methods and route_map.mcp_type == MCPType.EXCLUDE:
            out.update(methods)
    return out


# --- Шаг 4: route maps с expose_destructive ----------------------------------


def test_delete_excluded_unless_expose_destructive() -> None:
    default_maps = build_service_route_maps(_policy())
    assert {"DELETE", "TRACE", "OPTIONS"} <= _excluded_methods(default_maps)

    open_maps = build_service_route_maps(_policy(expose_destructive=True))
    excluded = _excluded_methods(open_maps)
    assert "DELETE" not in excluded  # DELETE с тегом agent может стать tool'ом
    assert {"TRACE", "OPTIONS"} <= excluded  # служебные методы — всегда exclude


# --- Шаг 3: новые поля политик ------------------------------------------------

SERVICES_YAML = """
services:
  - name: billing
    base_url: https://billing.internal.example
    audience: api://billing
    scopes_read: [billing.read]
    scopes_write: [billing.write]
    rate_limit_per_minute: 42
    expose_destructive: true
"""


def _write(tmp_path: Path, content: str) -> str:
    path = tmp_path / "services.yaml"
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_policy_new_fields_parsed(tmp_path: Path) -> None:
    policy = load_service_policies(_write(tmp_path, SERVICES_YAML))[0]
    assert policy.expose_destructive is True
    assert policy.rate_limit_per_minute == 42


def test_policy_new_fields_defaults() -> None:
    policy = _policy()
    assert policy.expose_destructive is False
    assert policy.rate_limit_per_minute is None


# --- Шаг 6 (подготовка): namespace rate limit ---------------------------------


async def test_namespace_isolates_counters() -> None:
    """Один client_id: лимит billing не блокирует crm и наоборот."""
    billing = RateLimiter(limit=1, window_seconds=60.0, namespace="billing")
    crm = RateLimiter(limit=1, window_seconds=60.0, namespace="crm")

    assert (await billing.check("user-1")).allowed
    assert (await crm.check("user-1")).allowed  # свой счётчик на другой сервис
    blocked = await billing.check("user-1")
    assert not blocked.allowed
    assert blocked.retry_after > 0


# --- Шаг 1: required scopes для вызова tools ----------------------------------


async def test_required_scopes_denied_before_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    """Нет ни одного required scope → ошибка до token exchange."""
    exchange = StubExchange()
    captured: list[httpx.Request] = []
    access = FakeAccess(scopes=["mcp.invoke"])
    client = _mock_client(
        exchange,
        monkeypatch,
        captured,
        access=access,
        required_scopes=("billing.read", "gateway.admin"),
    )

    with pytest.raises(InsufficientScopesError) as exc_info:
        await client.get("/invoices")

    assert exchange.calls == []  # до IdP не дошли
    assert captured == []  # и до сервиса тоже
    message = str(exc_info.value)
    assert "billing.read" in message  # actionable: какие scopes нужны
    assert "user-token" not in message  # без утечки токена


async def test_required_scopes_satisfied(monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = StubExchange()
    captured: list[httpx.Request] = []
    access = FakeAccess(scopes=["mcp.invoke", "gateway.admin"])
    client = _mock_client(
        exchange,
        monkeypatch,
        captured,
        access=access,
        required_scopes=("billing.read", "gateway.admin"),
    )

    await client.get("/invoices")

    assert captured[0].headers["Authorization"] == "Bearer svc-token"
    assert exchange.calls[0][1] == "api://billing"
