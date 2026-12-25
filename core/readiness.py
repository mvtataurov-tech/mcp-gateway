"""Downstream reachability for ``/readyz`` that never blocks the probe.

Probes run in the background, one task per server; ``/readyz`` waits only
briefly and otherwise answers with the last known results, so one hung server
cannot take every replica out of the Service. Probes bypass the circuit
breaker used by user traffic.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from services.registry import ServerRecord

Probe = Callable[[ServerRecord], Awaitable[bool]]


class ReadinessMonitor:
    def __init__(self, probe: Probe, *, ttl_s: float = 5.0, wait_s: float = 0.4) -> None:
        self._probe = probe
        self._ttl_s = ttl_s
        self._wait_s = wait_s
        self._results: dict[str, bool] = {}
        self._checked_at: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def healthy(self, servers: list[ServerRecord]) -> list[str]:
        """Names of reachable servers (refreshing stale results)."""
        now = time.monotonic()
        for server in servers:
            task = self._tasks.get(server.name)
            fresh = now - self._checked_at.get(server.name, float("-inf")) < self._ttl_s
            if not fresh and (task is None or task.done()):
                self._tasks[server.name] = asyncio.create_task(self._check(server))
        pending = [
            t for s in servers if (t := self._tasks.get(s.name)) is not None and not t.done()
        ]
        if pending:
            await asyncio.wait(pending, timeout=self._wait_s)
        return [s.name for s in servers if self._results.get(s.name)]

    async def _check(self, server: ServerRecord) -> None:
        try:
            result = await self._probe(server)
        except Exception:  # noqa: BLE001 — any failure means "not reachable"
            result = False
        self._results[server.name] = result
        self._checked_at[server.name] = time.monotonic()

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
