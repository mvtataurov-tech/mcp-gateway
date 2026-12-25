"""Fan-out aggregation of ``tools/list`` across all registered MCP servers.

Reliability model (graceful degradation):
  * every enabled server is polled in parallel via
    ``asyncio.gather(..., return_exceptions=True)``;
  * a failing/slow/dead/open-circuit server never breaks the whole request —
    its error is logged with ``target_server`` and reported in
    ``servers_failed``, while healthy servers contribute their tools;
  * tools of a failing server stay listed (still reported as degraded) for
    ``tool_stale_max_age_s``;
  * exposed names are stable: with more than one enabled server every tool is
    ``<server_name>_<tool_name>`` (``tool_namespace="collision"`` restores the
    old prefix-on-clash behaviour); a route map (exposed name -> server +
    original name) is kept for ``tools/call`` routing;
  * servers with a token-exchange ``audience`` are polled with the gateway's
    own service token, never with a user's one.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Callable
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
from services.token_exchange import TokenExchangeError, TokenExchangeService

logger = structlog.get_logger("mcp_gateway.aggregator")

Route = tuple[str, str]  # (server_name, original_tool_name)
SERVICE_PRINCIPAL = "gateway-service"
# mcp-server marks tools meant for the gateway, not for the agent, with this tag
INTERNAL_TAG = "gateway-internal"


def _is_internal(tool: dict[str, Any]) -> bool:
    meta = tool.get("_meta")
    if not isinstance(meta, dict):
        return False
    for key in ("fastmcp", "_fastmcp"):
        section = meta.get(key)
        tags = section.get("tags") if isinstance(section, dict) else None
        if isinstance(tags, list) and INTERNAL_TAG in tags:
            return True
    return False


def _is_read_only(tool: dict[str, Any]) -> bool:
    annotations = tool.get("annotations")
    return isinstance(annotations, dict) and annotations.get("readOnlyHint") is True


class AggregatedTools(BaseModel):
    """Result of one aggregation round."""

    tools: list[dict[str, Any]]  # wire-format MCP tool objects (possibly namespaced)
    routes: dict[str, Route]  # exposed name -> (server_name, original_tool_name)
    servers_ok: list[str]
    servers_failed: dict[str, str]  # server name -> sanitized reason
    per_server: dict[str, list[dict[str, Any]]] = {}  # raw lists, original names


class ToolsAggregator:
    def __init__(
        self,
        registry: ServiceRegistry,
        client: DownstreamClient,
        *,
        token_service: TokenExchangeService | None = None,
        namespace: str = "always",
        stale_max_age_s: float = 900.0,
        time_func: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._client = client
        self._token_service = token_service
        self._namespace = namespace
        self._stale_max_age_s = stale_max_age_s
        self._time_func = time_func
        self._routes: dict[str, Route] = {}
        self._read_only: frozenset[Route] = frozenset()
        self._last_tools: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @property
    def routes(self) -> dict[str, Route]:
        """Current exposed-name -> (server, original tool) mapping."""
        return self._routes

    def route(self, exposed_name: str) -> Route | None:
        """Resolve an exposed (possibly namespaced) tool name for tools/call."""
        return self._routes.get(exposed_name)

    async def service_headers(self, server: ServerRecord) -> dict[str, str] | None:
        """Gateway service identity for a protected server (None when not needed)."""
        service = self._token_service
        if service is None or not service.configured or not server.audience:
            return None
        token = await service.service_token(server.audience, list(server.scopes_read))
        return {"authorization": f"Bearer {token}"}

    def is_read_only(self, server_name: str, tool_name: str) -> bool:
        """True when the server annotated this tool ``readOnlyHint=true``."""
        return (server_name, tool_name) in self._read_only

    # ------------------------------------------------------------------ public --
    async def aggregate(self) -> AggregatedTools:
        servers = self._registry.enabled_servers()
        raw_results = await asyncio.gather(
            *(self._fetch_tools(server) for server in servers),
            return_exceptions=True,
        )

        per_server: dict[str, list[dict[str, Any]]] = {}
        servers_ok: list[str] = []
        servers_failed: dict[str, str] = {}

        for server, result in zip(servers, raw_results, strict=True):
            if isinstance(result, BaseException):
                reason = self._sanitize_reason(result)
                failures = self._registry.mark_failure(server.name)
                logger.bind(target_server=server.name).error(
                    "aggregate.server_failed",
                    reason=reason,
                    consecutive_failures=failures,
                )
                servers_failed[server.name] = reason
                last = self._last_tools.get(server.name)
                if last is not None and self._time_func() - last[0] <= self._stale_max_age_s:
                    per_server[server.name] = last[1]
            else:
                per_server[server.name] = result
                self._last_tools[server.name] = (self._time_func(), result)
                servers_ok.append(server.name)
                self._registry.mark_success(server.name, [str(t["name"]) for t in result])

        return self.publish_view(per_server, servers_ok, servers_failed)

    def publish_view(
        self,
        per_server: dict[str, list[dict[str, Any]]],
        servers_ok: list[str],
        servers_failed: dict[str, str],
    ) -> AggregatedTools:
        """Build the exposed list and route map from per-server tool lists.

        Also used by follower pods to adopt the list fetched by the leader.
        """
        for name in servers_ok:
            if name in per_server:
                self._last_tools[name] = (self._time_func(), per_server[name])
        pairs = [
            (server, per_server[server.name])
            for server in self._registry.enabled_servers()
            if server.name in per_server
        ]
        tools_out, routes = self._build_namespaced_tools(pairs)
        # atomic swap of the route map (single rebind)
        self._routes = routes
        self._read_only = frozenset(
            (server.name, str(tool["name"]))
            for server, tools in pairs
            for tool in tools
            if _is_read_only(tool)
        )

        return AggregatedTools(
            tools=tools_out,
            routes=routes,
            servers_ok=servers_ok,
            servers_failed=servers_failed,
            per_server=per_server,
        )

    # --------------------------------------------------------------- internals --
    async def _fetch_tools(self, server: ServerRecord) -> list[dict[str, Any]]:
        """Fetch ``tools/list`` from one server (idempotent → retry allowed)."""
        payload = {"jsonrpc": "2.0", "id": f"agg-{server.name}", "method": "tools/list"}
        data = await self._client.call(
            server,
            payload,
            allow_retry=True,
            extra_headers=await self.service_headers(server),
            principal=SERVICE_PRINCIPAL,
        )

        if "error" in data:
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a JSON-RPC error for tools/list",
                target_server=server.name,
                url=str(server.url),
            )

        result = data.get("result")
        tools = result.get("tools", []) if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a malformed tools/list response",
                target_server=server.name,
                url=str(server.url),
            )
        return [
            t
            for t in tools
            if isinstance(t, dict)
            and isinstance(t.get("name"), str)
            and t["name"]
            and not _is_internal(t)
        ]

    def _build_namespaced_tools(
        self, pairs: list[tuple[ServerRecord, list[dict[str, Any]]]]
    ) -> tuple[list[dict[str, Any]], dict[str, Route]]:
        """Merge tools under stable names; duplicates are dropped and logged."""
        counts = Counter(name for _, tools in pairs for name in {str(t["name"]) for t in tools})
        prefix_all = self._namespace == "always" and len(self._registry.enabled_servers()) > 1

        tools_out: list[dict[str, Any]] = []
        routes: dict[str, Route] = {}
        for server, raw_tools in pairs:
            for tool in raw_tools:
                original = str(tool["name"])
                prefixed = prefix_all or counts[original] > 1
                exposed = f"{server.name}_{original}" if prefixed else original
                if exposed in routes:
                    logger.error(
                        "aggregate.duplicate_tool",
                        tool=exposed,
                        target_server=server.name,
                        kept_server=routes[exposed][0],
                    )
                    continue
                tools_out.append({**tool, "name": exposed})
                routes[exposed] = (server.name, original)
        return tools_out, routes

    @staticmethod
    def _sanitize_reason(exc: BaseException) -> str:
        """Client-safe failure reason (no URLs / exception internals)."""
        if isinstance(exc, TokenExchangeError):
            return "authorization failed"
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
