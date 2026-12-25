"""Unit tests: fan-out tools/list aggregation with graceful degradation.

Key scenario (week-2 acceptance): 1 of 3 servers returns 503 or times out —
the gateway still returns the merged tool list from the other two.
"""

from __future__ import annotations

import json

import httpx

from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from services.registry import ServiceRegistry
from tests.conftest import DB_SERVER, FS_SERVER, GIT_SERVER, make_settings

FS_TOOLS = [{"name": "read_file", "description": "Read a file"}]
GIT_TOOLS = [{"name": "search", "description": "Search repos"}]
DB_TOOLS = [{"name": "query", "description": "Run SQL"}]

TOOLS_BY_HOST = {
    "fs-mcp.internal": FS_TOOLS,
    "git-mcp.internal": GIT_TOOLS,
    "db-mcp.internal": DB_TOOLS,
}


def make_aggregator(
    handler, servers=(FS_SERVER, GIT_SERVER, DB_SERVER), **kwargs
) -> ToolsAggregator:
    settings = make_settings(mcp_servers=list(servers))
    registry = ServiceRegistry.from_settings(settings)
    client = DownstreamClient(settings, transport=httpx.MockTransport(handler))
    return ToolsAggregator(registry, client, **kwargs)


def tools_response(request: httpx.Request) -> httpx.Response:
    """Healthy handler: returns the tool list for the requested host."""
    body = json.loads(request.content)
    assert body["method"] == "tools/list"
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": body.get("id"),
            "result": {"tools": TOOLS_BY_HOST[request.url.host]},
        },
    )


class TestHappyPath:
    async def test_merges_tools_from_all_servers(self):
        aggregator = make_aggregator(tools_response)
        result = await aggregator.aggregate()

        assert {t["name"] for t in result.tools} == {"fs_read_file", "git_search", "db_query"}
        assert set(result.servers_ok) == {"fs", "git", "db"}
        assert result.servers_failed == {}

    async def test_routes_map_exposed_to_original(self):
        aggregator = make_aggregator(tools_response)
        await aggregator.aggregate()

        assert aggregator.route("fs_read_file") == ("fs", "read_file")
        assert aggregator.route("db_query") == ("db", "query")
        assert aggregator.route("nope") is None

    async def test_empty_registry(self):
        aggregator = make_aggregator(tools_response, servers=())
        result = await aggregator.aggregate()

        assert result.tools == []
        assert result.servers_ok == [] and result.servers_failed == {}


class TestGracefulDegradation:
    async def test_one_server_503_others_still_succeed(self):
        """Acceptance: db returns 503 — gateway still serves fs + git tools."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "db-mcp.internal":
                return httpx.Response(503, text="service unavailable")
            return tools_response(request)

        aggregator = make_aggregator(handler)
        result = await aggregator.aggregate()

        # merged list from the two healthy servers
        assert {t["name"] for t in result.tools} == {"fs_read_file", "git_search"}
        assert set(result.servers_ok) == {"fs", "git"}
        assert set(result.servers_failed) == {"db"}
        # sanitized reason, no internal details
        assert "internal" not in result.servers_failed["db"]

    async def test_one_server_timeout_others_still_succeed(self):
        """Acceptance: db times out — gateway still serves fs + git tools."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "db-mcp.internal":
                raise httpx.ReadTimeout("read timed out", request=request)
            return tools_response(request)

        aggregator = make_aggregator(handler)
        result = await aggregator.aggregate()

        assert {t["name"] for t in result.tools} == {"fs_read_file", "git_search"}
        assert set(result.servers_ok) == {"fs", "git"}
        assert result.servers_failed["db"] == "timed out"

    async def test_jsonrpc_error_response_treated_as_failure(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "git-mcp.internal":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": json.loads(request.content)["id"],
                        "error": {"code": -32601, "message": "nope"},
                    },
                )
            return tools_response(request)

        aggregator = make_aggregator(handler)
        result = await aggregator.aggregate()

        assert {t["name"] for t in result.tools} == {"fs_read_file", "db_query"}
        assert set(result.servers_failed) == {"git"}

    async def test_failures_recorded_in_registry(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "db-mcp.internal":
                return httpx.Response(503)
            return tools_response(request)

        aggregator = make_aggregator(handler)
        await aggregator.aggregate()

        registry = aggregator._registry  # noqa: SLF001 — white-box assertion on cached metadata
        assert registry.get("db").consecutive_failures == 1
        assert registry.get("fs").tools == ["read_file"]
        assert registry.get("fs").last_success_at is not None

    async def test_all_servers_down_returns_empty_not_crash(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        aggregator = make_aggregator(handler)
        result = await aggregator.aggregate()

        assert result.tools == []
        assert set(result.servers_failed) == {"fs", "git", "db"}


class TestCollisionNamespacing:
    async def test_duplicate_tool_names_are_namespaced(self):
        shared = [{"name": "search", "description": "shared tool"}]
        TOOLS_BY_HOST["fs-mcp.internal"] = [*FS_TOOLS, *shared]
        try:
            aggregator = make_aggregator(tools_response, namespace="collision")
            result = await aggregator.aggregate()

            names = {t["name"] for t in result.tools}
            assert names == {
                "read_file",
                "fs_search",
                "git_search",
                "query",
            }  # unique keeps name, colliding get prefix

            # route map preserves originals for tools/call routing
            assert aggregator.route("fs_search") == ("fs", "search")
            assert aggregator.route("git_search") == ("git", "search")
            assert aggregator.route("read_file") == ("fs", "read_file")
        finally:
            TOOLS_BY_HOST["fs-mcp.internal"] = FS_TOOLS

    async def test_namespaced_tool_keeps_other_fields(self):
        shared = [{"name": "search", "description": "d", "inputSchema": {"type": "object"}}]
        original_fs = TOOLS_BY_HOST["fs-mcp.internal"]
        TOOLS_BY_HOST["fs-mcp.internal"] = [*shared]
        try:
            aggregator = make_aggregator(tools_response, servers=(FS_SERVER, GIT_SERVER))
            result = await aggregator.aggregate()

            fs_tool = next(t for t in result.tools if t["name"] == "fs_search")
            assert fs_tool["description"] == "d"
            assert fs_tool["inputSchema"] == {"type": "object"}
        finally:
            TOOLS_BY_HOST["fs-mcp.internal"] = original_fs
