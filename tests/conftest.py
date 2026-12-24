"""Shared fixtures/helpers for tests."""

from __future__ import annotations

import httpx

from core.config import MCPServerConfig, Settings
from services.downstream_client import DownstreamClient

FS_SERVER = MCPServerConfig(name="fs", url="http://fs-mcp.internal/mcp")
GIT_SERVER = MCPServerConfig(name="git", url="http://git-mcp.internal/mcp")
DB_SERVER = MCPServerConfig(name="db", url="http://db-mcp.internal/mcp")


def make_settings(**overrides) -> Settings:
    defaults: dict = {
        "mcp_servers": [FS_SERVER, GIT_SERVER],
        "log_level": "WARNING",
    }
    return Settings(**{**defaults, **overrides})


def make_client(handler, settings: Settings | None = None) -> DownstreamClient:
    """DownstreamClient wired to an httpx.MockTransport for deterministic tests."""
    return DownstreamClient(settings or make_settings(), transport=httpx.MockTransport(handler))
