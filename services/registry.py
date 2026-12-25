"""Dynamic, asyncio-safe registry of downstream MCP servers.

Design notes:
  * writes go through an ``asyncio.Lock`` (single event loop — the gateway is
    fully async); reads use lock-free snapshots of an immutable-by-convention
    dict, which is safe under CPython;
  * :class:`ServerRecord` extends static config (:class:`MCPServerConfig`)
    with cached runtime metadata: last known tool names, success timestamp and
    a consecutive-failure counter (used later by the circuit breaker);
  * hot reload reads a JSON/YAML file — the natural fit for a K8s ConfigMap
    mount (``/etc/mcp-gateway/servers.yaml``). The file is re-read on demand;
    a watcher/SIGHUP hook can call :meth:`ServiceRegistry.reload_from_file`.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterable
from pathlib import Path

import structlog
from pydantic import BaseModel

from core.config import MCPServerConfig, Settings

logger = structlog.get_logger("mcp_gateway.registry")


class ServerRecord(MCPServerConfig):
    """Registry entry: static config + cached runtime metadata."""

    tools: list[str] = []  # tool names from the last successful aggregation
    last_success_at: float | None = None
    consecutive_failures: int = 0


class RegistryFile(BaseModel):
    """Schema of the hot-reload file (JSON or YAML), e.g. a mounted ConfigMap.

    Example::

        servers:
          - name: fs
            url: http://fs-mcp.internal/mcp
          - name: git
            url: http://git-mcp.internal/mcp
            headers:
              authorization: Bearer ...
    """

    servers: list[MCPServerConfig]


class ServiceRegistry:
    """Holds the active MCP servers and their metadata."""

    def __init__(self, servers: Iterable[MCPServerConfig | ServerRecord] = ()) -> None:
        self._lock = asyncio.Lock()
        self._servers: dict[str, ServerRecord] = {}
        for item in servers:
            self._put(item)  # init-time fill; no concurrent access yet

    @classmethod
    def from_settings(cls, settings: Settings) -> ServiceRegistry:
        return cls(settings.mcp_servers)

    # ------------------------------------------------------------------ reads --
    def snapshot(self) -> list[ServerRecord]:
        """All records sorted by name (stable output for logs/health)."""
        return sorted(self._servers.values(), key=lambda s: s.name)

    def enabled_servers(self) -> list[ServerRecord]:
        """Servers eligible for fan-out aggregation."""
        return [s for s in self.snapshot() if s.enabled]

    def get(self, name: str) -> ServerRecord | None:
        return self._servers.get(name)

    # ----------------------------------------------------------------- writes --
    @staticmethod
    def _to_record(item: MCPServerConfig | ServerRecord) -> ServerRecord:
        if isinstance(item, ServerRecord):
            return item
        return ServerRecord.model_validate(item.model_dump())

    def _put(self, item: MCPServerConfig | ServerRecord) -> None:
        record = self._to_record(item)
        self._servers[record.name] = record

    async def upsert(self, item: MCPServerConfig | ServerRecord) -> ServerRecord:
        """Add or replace a single server (hot add)."""
        async with self._lock:
            record = self._to_record(item)
            previous = self._servers.get(record.name)
            if (
                previous is not None
                and isinstance(item, MCPServerConfig)
                and not isinstance(item, ServerRecord)
            ):
                # preserve cached runtime metadata when only config changed
                record.tools = previous.tools
                record.last_success_at = previous.last_success_at
                record.consecutive_failures = previous.consecutive_failures
            self._servers[record.name] = record
        logger.info("registry.upsert", server=record.name)
        return record

    async def remove(self, name: str) -> bool:
        """Remove a server; returns True if it existed."""
        async with self._lock:
            removed = self._servers.pop(name, None) is not None
        if removed:
            logger.info("registry.remove", server=name)
        return removed

    async def replace_all(self, servers: Iterable[MCPServerConfig | ServerRecord]) -> int:
        """Atomic full swap of the registry (hot reload primitive).

        The new mapping is fully validated *before* the lock is taken, so a
        bad file never leaves the registry half-updated.
        """
        incoming: dict[str, ServerRecord] = {}
        for item in servers:
            record = self._to_record(item)
            if record.name in incoming:
                raise ValueError(f"Duplicate MCP server name in config: {record.name!r}")
            # keep cached tool metadata for unchanged servers
            previous = self._servers.get(record.name)
            if (
                previous is not None
                and isinstance(item, MCPServerConfig)
                and not isinstance(item, ServerRecord)
            ):
                record.tools = previous.tools
                record.last_success_at = previous.last_success_at
                record.consecutive_failures = previous.consecutive_failures
            incoming[record.name] = record

        async with self._lock:
            self._servers = incoming  # single dict rebind — atomic swap
        logger.info("registry.replace_all", servers=sorted(incoming))
        return len(incoming)

    # ------------------------------------------------------------- hot reload --
    async def reload_from_file(self, path: str | Path) -> int:
        """Hot-reload the registry from a JSON/YAML file (K8s ConfigMap mount).

        Returns the number of servers loaded. Raises ``ValueError`` on
        duplicates and propagates parse errors so the caller can decide
        whether to keep serving with the previous generation.
        """
        p = Path(path)
        text = await asyncio.to_thread(p.read_text, encoding="utf-8")

        if p.suffix in (".yaml", ".yml"):
            import yaml  # local import: PyYAML only needed for YAML ConfigMaps

            data = yaml.safe_load(text)
        else:
            data = json.loads(text)

        parsed = RegistryFile.model_validate(data)
        count = await self.replace_all(parsed.servers)
        logger.info("registry.reload_from_file", path=str(p), servers=count)
        return count

    # ------------------------------------------------- runtime metadata updates --
    def mark_success(self, name: str, tools: list[str]) -> None:
        """Called by the aggregator after a successful fan-out fetch."""
        record = self._servers.get(name)
        if record is None:
            return
        record.tools = tools
        record.last_success_at = time.time()
        record.consecutive_failures = 0

    def mark_failure(self, name: str) -> int:
        """Called by the aggregator after a failed fetch; returns failure count."""
        record = self._servers.get(name)
        if record is None:
            return 0
        record.consecutive_failures += 1
        return record.consecutive_failures
