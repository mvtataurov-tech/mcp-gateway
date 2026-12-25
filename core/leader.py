""":class:`LeaderElector` — leader election over the StateStore lock primitive.

Why a leader at all: some gateway work must run **exactly once** across the
replica set (tools/list fan-out, JWKS refresh, stale-registry cleanup).
Running it on every pod multiplies downstream load and races on shared state;
running it nowhere means it never runs. A single elected leader does the job,
then notifies all pods over pub/sub so everyone refreshes local caches.

Protocol (simplified Bully/lease hybrid on top of ``StateStore`` locks):
  * every pod campaigns: ``acquire_lock("leader", ttl)`` — the store's SET NX
    semantics arbitrate; exactly one wins;
  * the leader renews every ``ttl/3`` seconds (:meth:`StateStore.renew_lock`)
    — a heartbeat that also detects lost leadership (renewal returns False →
    demote, then try to re-acquire on the next tick);
  * a dead leader stops renewing; after ``ttl`` seconds its lock expires and
    the next campaigning pod takes over (memory store: steal-on-expiry);
  * election publishes ``{"type": "leader_changed", "pod": ...}`` on the
    store's events channel (audit/alerting — data refresh is driven by the
    jobs themselves, see :mod:`core.background_tasks`).

Graceful shutdown (SIGTERM → uvicorn lifespan): :meth:`LeaderElector.stop`
releases the lock immediately, so a standby pod campaigns within one heartbeat
(``ttl/3``) instead of waiting for the TTL to elapse. In-flight HTTP requests
drain via uvicorn's graceful timeout while the shutdown sequence runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import uuid
from typing import Awaitable, Callable

import structlog
from prometheus_client import Counter, Gauge

from core.observability import REGISTRY
from core.state_store.base import StateStore

logger = structlog.get_logger("mcp_gateway.leader")

LEADER_GAUGE = Gauge(
    "mcp_gateway_is_leader",
    "1 when this pod currently holds the leader lock",
    ["pod"],
    registry=REGISTRY,
)
ELECTIONS_TOTAL = Counter(
    "mcp_gateway_leader_elections_total",
    "Leader elections observed by this pod (acquisitions after demotion/startup included)",
    registry=REGISTRY,
)

Sleeper = Callable[[float], Awaitable[None]]


class LeaderElector:
    """Campaigns for, renews and hands off the gateway leader lock."""

    LOCK_NAME = "leader"

    def __init__(
        self,
        state_store: StateStore,
        *,
        pod_id: str | None = None,
        ttl: int = 30,
        sleeper: Sleeper = asyncio.sleep,
    ) -> None:
        self._store = state_store
        self._pod_id = pod_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self._ttl = ttl
        self._sleeper = sleeper
        self._is_leader = False
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ reads --
    @property
    def pod_id(self) -> str:
        return self._pod_id

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    @property
    def state_store(self) -> StateStore:
        return self._store

    # -------------------------------------------------------------- lifecycle --
    def start(self) -> None:
        """Start the campaign loop (idempotent)."""
        if self._task is not None:
            return
        logger.info("leader.campaign_start", pod=self._pod_id, ttl_s=self._ttl)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Graceful shutdown (SIGTERM path): hand leadership over immediately.

        Cancels the campaign loop and — when we hold the lock — releases it so
        a standby campaigns within one heartbeat instead of waiting for TTL.
        """
        task, self._task = self._task, None
        was_leader = self._is_leader  # _run's finally demotes on cancellation
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if was_leader:
            await self._store.release_lock(self.LOCK_NAME)
            logger.info("leader.handoff", pod=self._pod_id)
            self._demote()

    # ----------------------------------------------------------------- campaign --
    async def _run(self) -> None:
        try:
            while True:
                await self._tick()
                await self._sleeper(self._ttl / 3)  # heartbeat period
        finally:
            # fail-safe: a dead campaign loop can no longer renew the lease,
            # so the pod must stop claiming leadership immediately.
            self._demote()

    async def _tick(self) -> None:
        if self._is_leader:
            if await self._store.renew_lock(self.LOCK_NAME, self._ttl):
                return
            # Renewal lost: TTL expired (we were stalled), the lock was stolen,
            # or Redis is unreachable. Demote first — jobs must not double-run —
            # then fall through to a fresh campaign attempt.
            logger.warning("leader.renewal_lost", pod=self._pod_id)
            self._demote()
        if await self._store.acquire_lock(self.LOCK_NAME, self._ttl):
            await self._elect()

    async def _elect(self) -> None:
        self._is_leader = True
        LEADER_GAUGE.labels(pod=self._pod_id).set(1)
        ELECTIONS_TOTAL.inc()
        logger.info("leader.elected", pod=self._pod_id, ttl_s=self._ttl)
        await self._store.publish(
            self._store.events_channel(),
            json.dumps({"type": "leader_changed", "pod": self._pod_id}),
        )

    def _demote(self) -> None:
        self._is_leader = False
        LEADER_GAUGE.labels(pod=self._pod_id).set(0)
