"""Leader-only background jobs and the runner that gates them on leadership.

Tasks split by scope (week 14):

  * **leader only** — work that must run exactly once across the replica set:
      - :class:`ToolsRefreshJob` — fan-out ``tools/list`` to every MCP server,
        persist per-server lists in the state store and notify all pods via
        ``cache_invalidated`` events (each pod re-reads through its
        :class:`~core.cache_refresher.LocalCacheRefresher`);
      - :class:`JwksRefreshJob` — hourly JWKS reload from the IdP;
      - :class:`RegistryCleanupJob` — evict MCP servers that have not answered
        (``last_success_at`` older than ``stale_after_s``) for a long time.
  * **every pod** — HTTP request handling, pub/sub subscriptions + local cache
    refresh (:mod:`core.cache_refresher`), health checks and metrics. These
    need no coordination by construction.

:class:`BackgroundTaskRunner` owns one loop per job: sleep(interval) →
leader check → run. A follower simply idles (the lock is the gate); a failing
job logs a warning instead of killing the loop — background refresh must never
take the pod down.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Awaitable, Callable, Iterable, Protocol, runtime_checkable

import structlog

from core.auth import JwksCache
from core.leader import LeaderElector
from core.state_store.base import StateStore
from services.aggregator import ToolsAggregator
from services.registry import ServiceRegistry

logger = structlog.get_logger("mcp_gateway.background")

Sleeper = Callable[[float], Awaitable[None]]


@runtime_checkable
class LeaderJob(Protocol):
    """A leader-gated periodic job."""

    name: str
    interval_s: float

    async def run_once(self) -> None: ...


class ToolsRefreshJob:
    """Leader-only: poll MCP servers, persist tool lists, notify all pods."""

    name = "tools_refresh"

    def __init__(
        self,
        state_store: StateStore,
        registry: ServiceRegistry,
        aggregator: ToolsAggregator,
        *,
        interval_s: float = 300.0,
        ttl: int = 300,
    ) -> None:
        self._store = state_store
        self._registry = registry
        self._aggregator = aggregator
        self.interval_s = interval_s
        self._ttl = ttl

    async def run_once(self) -> None:
        # aggregate() also marks success/failure per server in the registry —
        # that bookkeeping feeds RegistryCleanupJob's staleness detection.
        aggregated = await self._aggregator.aggregate()

        tools_by_name = {str(t.get("name")): t for t in aggregated.tools if isinstance(t, dict)}
        per_server: dict[str, list[dict]] = {}
        for exposed_name, (server_name, _original) in aggregated.routes.items():
            tool = tools_by_name.get(exposed_name)
            if tool is not None:
                per_server.setdefault(server_name, []).append(tool)

        channel = self._store.events_channel()
        for server in self._registry.enabled_servers():
            await self._store.set_tool_cache(server.name, per_server.get(server.name, []), self._ttl)
            # Notify every pod: re-read the (now fresh) list from the store.
            await self._store.publish(channel, json.dumps({"type": "cache_invalidated", "server": server.name}))
        logger.info(
            "background.tools_refreshed",
            servers_ok=aggregated.servers_ok,
            servers_failed=list(aggregated.servers_failed),
        )


class JwksRefreshJob:
    """Leader-only: hourly JWKS reload from the IdP (key-rotation safety net)."""

    name = "jwks_refresh"

    def __init__(self, state_store: StateStore, jwks_cache: JwksCache, *, interval_s: float = 3600.0) -> None:
        self._store = state_store
        self._jwks_cache = jwks_cache
        self.interval_s = interval_s

    async def run_once(self) -> None:
        keys = await self._jwks_cache.refresh(force=True)
        await self._store.publish(
            self._store.events_channel(),
            json.dumps({"type": "jwks_refreshed", "keys": keys}),
        )
        logger.info("background.jwks_refreshed", keys=keys)


class RegistryCleanupJob:
    """Leader-only: evict MCP servers silent for longer than ``stale_after_s``.

    A server with no successful fetch yet (``last_success_at is None``) is kept
    — it may simply be new; only records with an *old* success timestamp age out.
    Removals publish ``registry_changed`` so every pod's local cache converges.
    """

    name = "registry_cleanup"

    def __init__(self, state_store: StateStore, *, interval_s: float = 300.0, stale_after_s: float = 86400.0) -> None:
        self._store = state_store
        self.interval_s = interval_s
        self._stale_after_s = stale_after_s

    async def run_once(self) -> None:
        now = time.time()
        registry = await self._store.get_registry()
        removed: list[str] = []
        for name, record in registry.items():
            last_success = record.last_success_at
            if last_success is not None and now - last_success > self._stale_after_s:
                await self._store.remove_service(name)  # publishes registry_changed
                removed.append(name)
        if removed:
            logger.info("background.registry_cleanup", removed=sorted(removed), stale_after_s=self._stale_after_s)


class BackgroundTaskRunner:
    """Owns one loop per job; the leader lock is the gate."""

    def __init__(self, elector: LeaderElector, jobs: Iterable[LeaderJob], *, sleeper: Sleeper = asyncio.sleep) -> None:
        self._elector = elector
        self._jobs = list(jobs)
        self._sleeper = sleeper
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        """Spawn the job loops (idempotent)."""
        if self._tasks:
            return
        for job in self._jobs:
            self._tasks.append(asyncio.create_task(self._loop(job)))

    async def aclose(self) -> None:
        """Cancel all job loops (idempotent)."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _loop(self, job: LeaderJob) -> None:
        while True:
            await self._sleeper(job.interval_s)
            if not self._elector.is_leader:
                continue  # follower idles — exactly-once is the lock's job
            try:
                await job.run_once()
            except Exception as exc:  # noqa: BLE001 — сбой фона ≠ падение пода
                logger.warning("background.job_failed", job=job.name, reason=str(exc))
