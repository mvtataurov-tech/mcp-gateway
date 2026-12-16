"""Тесты route maps: from_openapi отдаёт ожидаемый набор инструментов.

Правила (порядок важен, первое совпадение побеждает):
  1. ^/(internal|admin|health)/.* → EXCLUDE
  2. DELETE/TRACE/OPTIONS        → EXCLUDE
  3. теги agent                  → TOOL
  4. .*                          → EXCLUDE (длинный хвост)
"""

from typing import Any

import pytest
from fastmcp.server.providers.openapi import OpenAPITool

from mcp_gateway.config import get_settings
from mcp_gateway.server import create_server


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # FIX: create_server без явных settings берёт get_settings() из env;
    # старт без JWKS-URL валидатор допускает только при явном dev-mode.
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()


# Прямые инструменты: только agent-тег + не служебный путь + не DELETE.
EXPECTED_OPENAPI_TOOLS = {"listUsers", "searchOrders"}
META_TOOL_NAMES = {"search_operations", "describe_operation", "invoke_operation"}


async def _tool_names(fixture_spec: dict[str, Any]) -> set[str]:
    # FIX(async-spec): create_server — корутина (волна 2); без await получали
    # coroutine вместо FastMCP → AttributeError: 'coroutine' object has no
    # attribute 'list_tools'.
    mcp = await create_server(spec=fixture_spec)
    return {tool.name for tool in await mcp.list_tools()}


async def test_from_openapi_creates_expected_tools(fixture_spec: dict[str, Any]) -> None:
    names = await _tool_names(fixture_spec)
    assert EXPECTED_OPENAPI_TOOLS <= names
    # Meta-tools зарегистрированы поверх сервера из from_openapi.
    assert META_TOOL_NAMES <= names


async def test_openapi_tools_are_fastmcp_openapi_tools(
    fixture_spec: dict[str, Any],
) -> None:
    """Инструменты созданы fastmcp (OpenAPITool), а не нашим кодом."""
    # FIX(async-spec): create_server — корутина; без await падал этот же тест.
    mcp = await create_server(spec=fixture_spec)
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    for name in EXPECTED_OPENAPI_TOOLS:
        assert isinstance(tools[name], OpenAPITool)


async def test_service_paths_excluded(fixture_spec: dict[str, Any]) -> None:
    """Правило 1: /internal, /admin, /health исключены (даже с тегом agent)."""
    names = await _tool_names(fixture_spec)
    assert "getMetrics" not in names  # /internal/metrics
    assert "rebuildIndex" not in names  # /admin/rebuild-index, НО с тегом agent
    assert "healthCheck" not in names  # /health


async def test_delete_excluded_even_with_agent_tag(fixture_spec: dict[str, Any]) -> None:
    """Правило 2: deleteUser имеет тег agent, но DELETE → исключён."""
    names = await _tool_names(fixture_spec)
    assert "deleteUser" not in names


async def test_long_tail_catchall_excluded(fixture_spec: dict[str, Any]) -> None:
    """Правило 4: публичные эндпоинты без тега agent — только через meta-tools."""
    names = await _tool_names(fixture_spec)
    assert "createUser" not in names
    assert "getUser" not in names
    assert "getReportSummary" not in names
