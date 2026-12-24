"""Fan-out aggregation of ``tools/list`` across all registered MCP servers.

Reliability model (graceful degradation):
  * every enabled server is polled in parallel via
    ``asyncio.gather(..., return_exceptions=True)``;
  * a failing/slow/dead/open-circuit server never breaks the whole request —
    its error is logged with ``target_server`` and reported in
    ``servers_failed``, while healthy servers contribute their tools;
  * name collisions between servers are resolved by namespacing:
    colliding tools are exposed as ``<server_name>_<tool_name>`` and a route
    map (exposed name -> server + original tool name) is kept for later
    ``tools/call`` routing.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import structlog
from pydantic import BaseModel

from services.downstream_client import (
    BulkheadExhaustedError,
    CircuitOpenError,
    DownstreamClient,
    UpstreamBadResponseError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from services.registry import ServerRecord, ServiceRegistry

logger = structlog.get_logger("mcp_gateway.aggregator")

Route = tuple[str, str]  # (server_name, original_tool_name)


class AggregatedTools(BaseModel):
    """Result of one aggregation round."""

    tools: list[dict[str, Any]]  # wire-format MCP tool objects (possibly namespaced)
    routes: dict[str, Route]  # exposed name -> (server_name, original_tool_name)
    servers_ok: list[str]
    servers_failed: dict[str, str]  # server name -> sanitized reason


class ToolsAggregator:
    def __init__(self, registry: ServiceRegistry, client: DownstreamClient) -> None:
        self._registry = registry
        self._client = client
        self._routes: dict[str, Route] = {}

    @property
    def routes(self) -> dict[str, Route]:
        """Current exposed-name -> (server, original tool) mapping."""
        return self._routes

    def route(self, exposed_name: str) -> Route | None:
        """Resolve an exposed (possibly namespaced) tool name for tools/call."""
        return self._routes.get(exposed_name)

    # ------------------------------------------------------------------ public --
    async def aggregate(self) -> AggregatedTools:
        servers = self._registry.enabled_servers()
        raw_results = await asyncio.gather(
            *(self._fetch_tools(server) for server in servers),
            return_exceptions=True,
        )

        ok_pairs: list[tuple[ServerRecord, list[dict[str, Any]]]] = []
        servers_ok: list[str] = []
        servers_failed: dict[str, str] = {}

        for server, result in zip(servers, raw_results):
            if isinstance(result, BaseException):
                reason = self._sanitize_reason(result)
                failures = self._registry.mark_failure(server.name)
                logger.bind(target_server=server.name).error(
                    "aggregate.server_failed",
                    reason=reason,
                    consecutive_failures=failures,
                )
                servers_failed[server.name] = reason
            else:
                ok_pairs.append((server, result))
                servers_ok.append(server.name)
                self._registry.mark_success(
                    server.name,
                    [str(t.get("name", "")) for t in result if isinstance(t, dict) and t.get("name")],
                )

        tools_out, routes = self._build_namespaced_tools(ok_pairs)
        # atomic swap of the route map (single rebind)
        self._routes = routes

        return AggregatedTools(
            tools=tools_out,
            routes=routes,
            servers_ok=servers_ok,
            servers_failed=servers_failed,
        )

    # --------------------------------------------------------------- internals --
    async def _fetch_tools(self, server: ServerRecord) -> list[dict[str, Any]]:
        """Fetch ``tools/list`` from one server (idempotent → retry allowed)."""
        payload = {"jsonrpc": "2.0", "id": f"agg-{server.name}", "method": "tools/list"}
        data = await self._client.call(server, payload, allow_retry=True)

        if not isinstance(data, dict):
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a malformed tools/list response",
                target_server=server.name,
                url=str(server.url),
            )
        if "error" in data and "result" not in data:
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a JSON-RPC error for tools/list",
                target_server=server.name,
                url=str(server.url),
            )

        result = data.get("result") or {}
        tools = result.get("tools", []) if isinstance(result, dict) else []
        if not isinstance(tools, list):
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a malformed tools/list response",
                target_server=server.name,
                url=str(server.url),
            )
        return [t for t in tools if isinstance(t, dict) and t.get("name")]

    def _build_namespaced_tools(
        self, ok_pairs: list[tuple[ServerRecord, list[dict[str, Any]]]]
    ) -> tuple[list[dict[str, Any]], dict[str, Route]]:
        """Merge tools and namespace colliding names as ``<server>_<tool>``."""
        counts = Counter(str(t["name"]) for _, tools in ok_pairs for t in tools)

        tools_out: list[dict[str, Any]] = []
        routes: dict[str, Route] = {}
        for server, raw_tools in ok_pairs:
            for tool in raw_tools:
                original = str(tool["name"])
                exposed = f"{server.name}_{original}" if counts[original] > 1 else original
                tools_out.append({**tool, "name": exposed})
                routes[exposed] = (server.name, original)
        return tools_out, routes

    @staticmethod
    def _sanitize_reason(exc: BaseException) -> str:
        """Client-safe failure reason (no URLs / exception internals)."""
        if isinstance(exc, UpstreamTimeoutError):
            return "timed out"
        if isinstance(exc, UpstreamNetworkError):
            return "unreachable"
        if isinstance(exc, CircuitOpenError):
            return "temporarily unavailable"
        if isinstance(exc, BulkheadExhaustedError):
            return "at capacity"
        if isinstance(exc, UpstreamBadResponseError):
            return exc.message
        return "aggregation error"
