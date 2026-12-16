"""Курированные tools billing (шаг 5): шейпинг, скрытые параметры,
ошибки в actionable-dict и изоляция пользователей.
"""

import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from mcp_gateway import executor as executor_module
from mcp_gateway.billing_tools import register_billing_tools
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import ServiceToken


@dataclass
class FakeAccess:
    """Дакл-тип AccessToken из fastmcp-контекста."""

    token: str = "user-token-A"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["billing.read"])
    claims: dict[str, Any] = field(default_factory=dict)


class StubExchange:
    """Обмен со своим токеном на каждого subject (для проверки изоляции)."""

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
        return ServiceToken(access_token=f"svc::{subject_token}", expires_at=time.time() + 300)


def _billing_policy(**overrides: Any) -> ServicePolicy:
    defaults: dict[str, Any] = {
        "name": "billing",
        "base_url": "http://billing.test",
        "audience": "api://billing",
        "scopes_read": ("billing.read",),
        "scopes_write": ("billing.write",),
        "api_version": "2024-11-01",
    }
    defaults.update(overrides)
    return ServicePolicy(**defaults)


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], Awaitable[httpx.Response]],
    *,
    access: FakeAccess | None = None,
    exchange: StubExchange | None = None,
    **policy_overrides: Any,
) -> SimpleNamespace:
    """Стенд: mock IdP-exchange + mock downstream + зарегистрированные tools."""
    captured: list[httpx.Request] = []

    async def recording_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return await handler(request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(recording_handler), base_url="http://billing.test"
    )
    ex = exchange or StubExchange()
    state: dict[str, Any] = {
        "access": access if access is not None else FakeAccess(claims={"tenant_id": "t-7"})
    }
    monkeypatch.setattr(executor_module, "current_executor_context", lambda: state["access"])

    mcp = FastMCP("test-gw")
    tools = register_billing_tools(
        mcp,
        policies=[_billing_policy(**policy_overrides)],
        token_exchange=ex,  # type: ignore[arg-type]
        client=client,
    )
    assert tools is not None
    return SimpleNamespace(tools=tools, exchange=ex, captured=captured, state=state, mcp=mcp)


# --- шейпинг и скрытые параметры ---------------------------------------------


async def test_find_customer_shapes_and_hides_params(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shaped-ответ + скрытые заголовки; вниз ушёл обменный токен, не входящий."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"customer_id": "c-1", "name": "Demo", "internal_note": "x"},
                {"customer_id": "c-2", "name": "Second", "internal_note": "y"},
            ],
        )

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["find_customer_by_identifier"]("demo@example.com")

    assert result["total"] == 2
    assert result["truncated"] is False

    request = stand.captured[0]
    # Скрытые параметры — заголовками, не схемой tool'а.
    assert request.headers["X-Tenant-ID"] == "t-7"
    assert request.headers["X-API-Version"] == "2024-11-01"
    assert request.headers["X-Request-ID"]
    # Нет passthrough: вниз ушёл обменный токен, а не входящий user-token.
    assert request.headers["Authorization"] == "Bearer svc::user-token-A"


async def test_truncated_list_with_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """30 элементов при page_limit=5 → truncated=true + hint (шаг 8, п.13)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"customer_id": f"c-{i}"} for i in range(30)])

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["find_customer_by_identifier"]("demo@example.com")

    assert len(result["items"]) == 5
    assert result["total"] == 30
    assert result["truncated"] is True
    assert "hint" in result


async def test_invalid_identifier_type_is_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["find_customer_by_identifier"]("x", identifier_type="passport")

    assert result["error"] == "invalid_argument"
    assert "email" in result["hint"]
    assert stand.captured == []  # до downstream не дошли


# --- ошибки downstream → actionable-dict --------------------------------------


async def test_422_maps_to_validation_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """422 от downstream → validation_failed с server_detail (шаг 8, п.14)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"loc": ["query", "q"], "msg": "field required"}]},
        )

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["search_invoices"]("INV")

    assert result["error"] == "validation_failed"
    assert result["status_code"] == 422
    assert result["server_detail"] is not None


async def test_404_maps_to_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if "ord-missing" in request.url.path:
            return httpx.Response(404, json={"detail": "order not found"})
        return httpx.Response(200, json=[])

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["get_order_status"]("ord-missing")

    assert result["error"] == "not_found"
    # Второй вызов (события) не делался — ранний выход.
    assert all("events" not in req.url.path for req in stand.captured)


async def test_get_order_status_combines_two_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json=[{"event_id": "ev-1", "type": "paid"}])
        return httpx.Response(200, json={"order_id": "ord-1", "status": "paid", "total": 1999.0})

    stand = _setup(monkeypatch, handler)
    result = await stand.tools["get_order_status"]("ord-1")

    assert result["order"]["status"] == "paid"
    assert result["recent_events"]["total"] == 1
    assert len(stand.captured) == 2


# --- изоляция пользователей (шаг 8, п.5–6) ------------------------------------


async def test_two_users_get_their_own_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два вызова от разных пользователей: subject'ы раздельные,
    downstream-токены не перемешались."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    stand = _setup(monkeypatch, handler)

    stand.state["access"] = FakeAccess(token="user-A", claims={})
    await stand.tools["find_customer_by_identifier"]("a@example.com")
    stand.state["access"] = FakeAccess(token="user-B", claims={})
    await stand.tools["find_customer_by_identifier"]("b@example.com")

    subjects = [call[0] for call in stand.exchange.calls]
    assert subjects == ["user-A", "user-B"]
    auth_headers = [req.headers["Authorization"] for req in stand.captured]
    assert auth_headers == ["Bearer svc::user-A", "Bearer svc::user-B"]


# --- схемы tools: скрытые параметры не торчат ---------------------------------


async def test_hidden_params_not_in_tool_schemas(monkeypatch: pytest.MonkeyPatch) -> None:
    """tenant/api_version/request_id — только заголовки, не аргументы."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    stand = _setup(monkeypatch, handler)
    forbidden = {"tenant_id", "tenant", "api_version", "request_id", "correlation_id"}
    for name, fn in stand.tools.items():
        params = set(inspect.signature(fn).parameters)
        assert not (params & forbidden), f"{name}: скрытый параметр в схеме: {params & forbidden}"

    find_params = set(inspect.signature(stand.tools["find_customer_by_identifier"]).parameters)
    assert find_params == {"identifier", "identifier_type"}


async def test_tools_registered_on_fastmcp(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    stand = _setup(monkeypatch, handler)
    registered = {tool.name for tool in await stand.mcp.list_tools()}
    assert {
        "find_customer_by_identifier",
        "get_customer_recent_payments",
        "get_order_status",
        "search_invoices",
    } <= set(registered)


def test_no_billing_policy_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Политик billing нет → register возвращает None, сервер не падает."""
    mcp = FastMCP("test-gw")
    result = register_billing_tools(
        mcp,
        policies=[_billing_policy(name="crm", audience="api://crm")],
    )
    assert result is None
