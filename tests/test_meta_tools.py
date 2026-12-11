"""Тесты meta-tools на фикстурной спеке (httpx.MockTransport, без сети)."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from mcp_gateway.index import build_index
from mcp_gateway.meta_tools import MetaTools, register_meta_tools

BASE_URL = "https://api.internal.example"
Handler = Callable[[httpx.Request], httpx.Response]


def _make_tools(
    fixture_spec: dict[str, Any], handler: Handler
) -> tuple[MetaTools, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(recording), base_url=BASE_URL
    )
    mcp = FastMCP("meta-test")
    tools = register_meta_tools(mcp, operations=build_index(fixture_spec), client=client)
    return tools, requests


@pytest.fixture
def users_handler() -> Handler:
    """25 пользователей в ответе — проверяем лимит шейпера."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {"id": str(i), "name": f"user-{i}", "email": f"u{i}@example.com", "role": "x"}
                for i in range(25)
            ],
        )

    return handler


# --- search_operations -------------------------------------------------


async def test_search_ranks_and_limits(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    results = await tools.search("user")
    assert 0 < len(results) <= 10
    ids = [r["operation_id"] for r in results]
    # listUsers/getUser/createUser/deleteUser содержат "user" в operation_id.
    assert "listUsers" in ids
    assert "getUser" in ids
    # У каждого кандидата есть method/path/summary/tags.
    first = results[0]
    assert {"operation_id", "method", "path", "summary", "tags"} <= set(first)


async def test_search_service_filter(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    results = await tools.search("order", service="orders")
    assert results, "searchOrders должен найтись по сервису orders"
    for r in results:
        assert "orders" in r["tags"] or r["path"].startswith("/orders")


async def test_search_no_match(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    assert await tools.search("zzz-ничего-такого") == []


# --- describe_operation --------------------------------------------------


async def test_describe_get_user(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    described = await tools.describe("getUser")
    assert described["method"] == "GET"
    assert described["path"] == "/users/{userId}"
    params = {p["name"]: p for p in described["parameters"]}
    assert params["userId"]["required"] is True
    assert params["userId"]["in"] == "path"
    # Пример корректного вызова.
    assert described["example_request"] == {"userId": "<userId>"}


async def test_describe_unknown_operation(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    result = await tools.describe("nope")
    assert result["error"] == "not_found"


# --- invoke_operation ----------------------------------------------------


async def test_invoke_success_shapes_list(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, requests = _make_tools(fixture_spec, users_handler)
    result = await tools.invoke("listUsers", {"limit": 5})

    # Запрос ушёл на правильный путь с query-параметром.
    assert str(requests[0].url).startswith(f"{BASE_URL}/users")
    assert "limit=5" in str(requests[0].url)

    envelope = result["result"]
    assert result["operation_id"] == "listUsers"
    assert result["status_code"] == 200
    assert len(envelope["items"]) == 20  # default limit=20
    assert envelope["total"] == 25
    assert envelope["truncated"] is True
    assert "hint" in envelope


async def test_invoke_fields_projection(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    result = await tools.invoke("listUsers", {}, fields="id,name")
    items = result["result"]["items"]
    assert all(set(item) == {"id", "name"} for item in items)


async def test_invoke_missing_path_params(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, requests = _make_tools(fixture_spec, users_handler)
    result = await tools.invoke("getUser", {})
    assert result["error"] == "missing_path_params"
    assert "userId" in result["message"]
    assert result["example_request"] == {"userId": "<userId>"}
    assert requests == []  # до сети не дошли


async def test_invoke_422_readable(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"loc": ["body", "email"], "msg": "invalid email"}]},
        )

    tools, _ = _make_tools(fixture_spec, handler)
    result = await tools.invoke("createUser", {"name": "x"})
    assert result["error"] == "validation_failed"
    assert result["status_code"] == 422
    assert result["server_detail"][0]["msg"] == "invalid email"
    # Пример правильного формата в hint.
    assert "Пример корректного вызова" in result["hint"]


async def test_invoke_401_readable(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, lambda r: httpx.Response(401))
    result = await tools.invoke("listUsers", {})
    assert result["error"] == "unauthorized"
    assert "токен" in result["message"].lower()


async def test_invoke_5xx_retry_after(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(
        fixture_spec,
        lambda r: httpx.Response(503, headers={"Retry-After": "60"}),
    )
    result = await tools.invoke("listUsers", {})
    assert result["error"] == "upstream_error"
    assert result["retry_after_seconds"] == 60


async def test_invoke_unknown_operation(
    fixture_spec: dict[str, Any], users_handler: Handler
) -> None:
    tools, _ = _make_tools(fixture_spec, users_handler)
    result = await tools.invoke("nope", {})
    assert result["error"] == "not_found"
    # JSON-совместимость результата (для structured content).
    json.dumps(result, ensure_ascii=False)
