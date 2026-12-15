"""Регрессия на путь монтирования MCP-эндпоинта.

Исторический баг: mount("/mcp") + streamable_http_path="/mcp" давали
рабочий URL /mcp/mcp (Starlette срезает префикс mount'а), а клиент
стучался в /mcp и получал 404 → McpError("Session terminated").
Здесь проверяем, что initialize отвечает ровно на POST /mcp.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from mcp_gateway.config import get_settings
from mcp_gateway.server import create_app

INITIALIZE: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # FIX: сервер в этих тестах стартует без JWKS-URL — валидатор Settings
    # требует явного dev-mode (MCP_DEV_MODE=true), иначе fail fast.
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()


def test_initialize_responds_on_mcp_path(fixture_spec: dict[str, Any]) -> None:
    app = create_app(spec=fixture_spec)
    # Context manager запускает lifespan → session manager стартует.
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            json=INITIALIZE,
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert response.status_code == 200
        # Stateless-режим отдаёт SSE-поток с JSON-RPC результатом initialize.
        assert "mcp-gateway" in response.text


def test_health_routes_win_over_root_mount(fixture_spec: dict[str, Any]) -> None:
    """/health и /ready регистрируются до root-mount'а и не перекрываются."""
    app = create_app(spec=fixture_spec)
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
