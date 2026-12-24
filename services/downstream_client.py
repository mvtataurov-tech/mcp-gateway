"""HTTP client for downstream MCP servers.

Reliability rules:
  * a single shared ``httpx.AsyncClient`` with **hard timeouts**
    (connect: 2s, read/write/pool: 10s by default);
  * every transport failure is translated into a typed gateway error
    (:class:`UpstreamTimeoutError` / :class:`UpstreamNetworkError` /
    :class:`UpstreamBadResponseError`) that carries the raw details for logs,
    while ``message`` stays sanitized (no internal topology leaks to clients).
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from core.config import MCPServerConfig, Settings

logger = structlog.get_logger("mcp_gateway.downstream")


# --------------------------------------------------------------------------- #
# Typed gateway errors
# --------------------------------------------------------------------------- #
class UpstreamError(Exception):
    """Base class for downstream failures.

    ``message`` is safe to expose to clients (sanitized);
    ``url`` / ``target_server`` are for logs and observability only.
    """

    def __init__(self, message: str, *, target_server: str | None, url: str) -> None:
        super().__init__(message)
        self.message = message
        self.target_server = target_server
        self.url = url


class UpstreamTimeoutError(UpstreamError):
    """Downstream connect/read timeout."""


class UpstreamNetworkError(UpstreamError):
    """DNS / TCP / TLS level failure (connection refused, reset, ...)."""


class UpstreamBadResponseError(UpstreamError):
    """Downstream answered with an error status or a non-JSON body."""


# --------------------------------------------------------------------------- #
# Server registry
# --------------------------------------------------------------------------- #
def build_server_registry(settings: Settings) -> dict[str, MCPServerConfig]:
    """Build ``name -> MCPServerConfig`` mapping from settings (fail fast on duplicates)."""
    registry: dict[str, MCPServerConfig] = {}
    for server in settings.mcp_servers:
        if not server.enabled:
            continue
        if server.name in registry:
            raise ValueError(f"Duplicate MCP server name in config: {server.name!r}")
        registry[server.name] = server
    return registry


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class DownstreamClient:
    """Thin, failure-tolerant wrapper over ``httpx.AsyncClient``."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        timeout = httpx.Timeout(
            read=settings.downstream_read_timeout_s,
            connect=settings.downstream_connect_timeout_s,
        )
        limits = httpx.Limits(
            max_connections=settings.downstream_pool_max_connections,
            max_keepalive_connections=settings.downstream_pool_max_keepalive,
        )
        self._client = httpx.AsyncClient(
            timeout=timeout,
            limits=limits,
            follow_redirects=False,
            transport=transport,  # injectable for tests (httpx.MockTransport)
        )

    @property
    def timeout(self) -> httpx.Timeout:
        return self._client.timeout

    async def call(self, server: MCPServerConfig, payload: dict[str, Any]) -> dict[str, Any]:
        """POST a JSON-RPC envelope to the downstream MCP server.

        Raises typed :class:`UpstreamError` subclasses on transport failures;
        returns the decoded JSON body otherwise.
        """
        log = logger.bind(target_server=server.name)
        url = str(server.url)

        try:
            response = await self._client.post(url, json=payload, headers=dict(server.headers))
        except httpx.TimeoutException as exc:
            log.error("upstream.timeout", url=url, error_type=type(exc).__name__)
            raise UpstreamTimeoutError(
                "Upstream MCP server timed out",
                target_server=server.name,
                url=url,
            ) from exc
        except httpx.NetworkError as exc:
            log.error("upstream.network_error", url=url, error_type=type(exc).__name__)
            raise UpstreamNetworkError(
                "Upstream MCP server unreachable",
                target_server=server.name,
                url=url,
            ) from exc

        if response.status_code >= 400:
            log.error("upstream.http_error", url=url, status=response.status_code)
            raise UpstreamBadResponseError(
                "Upstream MCP server returned an error",
                target_server=server.name,
                url=url,
            )

        try:
            return response.json()
        except ValueError as exc:
            log.error("upstream.bad_json", url=url)
            raise UpstreamBadResponseError(
                "Upstream MCP server returned a non-JSON body",
                target_server=server.name,
                url=url,
            ) from exc

    async def aclose(self) -> None:
        await self._client.aclose()
