"""Тесты сервера: создание FastMCP и корневого ASGI-приложения."""

import pytest
from fastmcp import FastMCP

from mcp_gateway.config import Settings
from mcp_gateway.server import create_app, create_server

SPEC_URL = "http://spec.internal/openapi.json"


@pytest.fixture()
def settings() -> Settings:
    return Settings(openapi_spec_url=SPEC_URL)


def test_create_server_returns_fastmcp(settings: Settings) -> None:
    server = create_server(settings)
    assert isinstance(server, FastMCP)
    assert server.name == "mcp-gateway"


def test_create_app_mounts_mcp_and_health(settings: Settings) -> None:
    app = create_app(settings)
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/mcp" in paths
    assert "/health" in paths
    assert "/ready" in paths
