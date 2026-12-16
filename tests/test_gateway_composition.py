"""Композиция: per-service from_openapi + mount в корневой сервер."""

from typing import Any

from fastmcp import FastMCP

from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.services_server import create_service_server, mount_services

ORDERS_SPEC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Orders API", "version": "1.0.0"},
    "paths": {
        "/orders/{order_id}": {
            "get": {
                "operationId": "get_order",
                "tags": ["agent"],
                "summary": "Заказ по id",
                "parameters": [
                    {
                        "name": "order_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"200": {"description": "ok"}},
            },
            "delete": {
                "operationId": "delete_order",
                "tags": ["agent"],
                "parameters": [
                    {
                        "name": "order_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {"204": {"description": "ok"}},
            },
        },
        "/orders": {
            "get": {
                "operationId": "list_orders",
                "tags": ["orders"],  # без agent → только invoke_operation
                "responses": {"200": {"description": "ok"}},
            },
        },
    },
}

CUSTOMERS_SPEC: dict[str, Any] = {
    "openapi": "3.1.0",
    "info": {"title": "Customers API", "version": "1.0.0"},
    "paths": {
        "/customers/{id}": {
            "get": {
                "operationId": "get_customer",
                "tags": ["agent"],
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
                ],
                "responses": {"200": {"description": "ok"}},
            },
        },
    },
}

POLICIES = [
    ServicePolicy(
        name="orders",
        base_url="http://orders.test",
        audience="orders-api",
        scopes_read=("orders.read",),
        scopes_write=("orders.write",),
    ),
    ServicePolicy(
        name="customers",
        base_url="http://customers.test",
        audience="customers-api",
        scopes_read=("customers.read",),
        scopes_write=("customers.write",),
    ),
]


async def test_create_service_server_builds_tools() -> None:
    policy = POLICIES[0]
    server = create_service_server(policy, spec=ORDERS_SPEC)
    tools = await server.get_tools()
    names = {tool.name for tool in tools.values()}
    # get_order — тег agent → прямой инструмент; delete отсечён route map'ом.
    assert any("get_order" in name for name in names)
    assert not any("delete_order" in name for name in names)


async def test_mount_services_exposes_tools_in_root() -> None:
    root = FastMCP("mcp-gateway")
    # FIX(async-spec): mount_services — корутина (load_policy_spec async).
    mounted = await mount_services(
        root,
        POLICIES,
        specs={"orders": ORDERS_SPEC, "customers": CUSTOMERS_SPEC},
    )
    assert len(mounted) == 2

    tools = await root.get_tools()
    names = {tool.name for tool in tools.values()}
    # Инструменты обоих сервисов видны в корне (префиксует fastmcp).
    assert any("get_order" in name for name in names)
    assert any("get_customer" in name for name in names)


async def test_mount_skips_service_without_spec() -> None:
    root = FastMCP("mcp-gateway")
    policies = [
        POLICIES[0],
        ServicePolicy(name="ghost", base_url="http://ghost.test", audience="ghost"),
    ]
    mounted = await mount_services(root, policies, specs={"orders": ORDERS_SPEC})
    # ghost без spec_path/url и без переопределения → пропущен, не упав.
    assert len(mounted) == 1
