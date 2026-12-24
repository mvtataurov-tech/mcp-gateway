""":class:`InMemoryStateStore` — single-pod StateStore implementation.

Design notes:
  * registry lives in a plain dict guarded by an ``asyncio.Lock`` (the whole
    gateway is one event loop, so the lock only serialises coroutines);
  * tool-cache entries are ``(expires_at, tools)`` tuples with lazy pruning —
    expiry is checked against :func:`time.time` (freezegun-friendly, unlike
    ``cachetools.TTLCache`` whose default timer is monotonic);
  * rate limiting is a sliding window: a deque of timestamps per key,
    pruned on every check;
  * locks are one ``asyncio.Lock`` per name — ``acquire_lock`` is the
    non-blocking variant (``locked()`` probe + acquire, no await in between,
    hence race-free under a single loop);
  * pub/sub degrades to local :class:`asyncio.Queue` pump tasks purely for
    interface parity with the Redis store — messages never leave the process.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import deque

import structlog

from core.config import Settings
from core.state_store.base import Service, ToolList

logger = structlog.get_logger("mcp_gateway.state_store.memory")


class InMemoryStateStore:
    """Process-local state store for single-pod deployments."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings
        # registry -----------------------------------------------------------------
        self._registry_lock = asyncio.Lock()
        self._registry: dict[str, Service] = {}
        # tool cache: server_name -> (expires_at_epoch_s, tools)
        self._tool_cache: dict[str, tuple[float, ToolList]] = {}
        # rate limiting: key -> deque of hit timestamps (epoch seconds)
        self._rate_windows: dict[str, deque[float]] = {}
        # locks: name -> asyncio.Lock (+ guard for lazy creation)
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_guard = asyncio.Lock()
        # pub/sub: channel -> subscriber queues + pump tasks
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        self._pump_tasks: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------- registry --
    async def get_registry(self) -> dict[str, Service]:
        return dict(self._registry)

    async def set_service(self, service: Service) -> None:
        async with self._registry_lock:
            self._registry[service.name] = service

    async def remove_service(self, name: str) -> None:
        async with self._registry_lock:
            removed = self._registry.pop(name, None)
        if removed is not None:
            logger.debug("state_store.memory.service_removed", server=name)

    # ------------------------------------------------------------ tool cache --
    def _prune_tool_cache(self, now: float) -> None:
        expired = [key for key, (expires_at, _) in self._tool_cache.items() if expires_at <= now]
        for key in expired:
            del self._tool_cache[key]

    async def get_tool_cache(self, server_name: str) -> ToolList | None:
        now = time.time()
        self._prune_tool_cache(now)
        entry = self._tool_cache.get(server_name)
        return entry[1] if entry is not None else None

    async def set_tool_cache(self, server_name: str, tools: ToolList, ttl: int) -> None:
        now = time.time()
        self._prune_tool_cache(now)
        self._tool_cache[server_name] = (now + ttl, tools)

    async def invalidate_tool_cache(self, server_name: str) -> None:
        self._tool_cache.pop(server_name, None)

    # ------------------------------------------------------------ rate limit --
    async def check_rate_limit(self, key: str, limit: int, window: int) -> bool:
        now = time.time()
        cutoff = now - window
        hits = self._rate_windows.setdefault(key, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    # ----------------------------------------------------------------- locks --
    async def acquire_lock(self, name: str, ttl: int) -> bool:
        async with self._lock_guard:
            lock = self._locks.get(name)
            if lock is None:
                lock = self._locks[name] = asyncio.Lock()
        # No await between the probe and the acquire → race-free on one loop.
        if lock.locked():
            return False
        await lock.acquire()
        logger.debug("state_store.memory.lock_acquired", lock=name, ttl=ttl)
        return True

    async def release_lock(self, name: str) -> None:
        async with self._lock_guard:
            lock = self._locks.get(name)
            if lock is not None:
                if lock.locked():
                    lock.release()
                    logger.debug("state_store.memory.lock_released", lock=name)

    # --------------------------------------------------------------- pub/sub --
    async def publish(self, channel: str, message: str) -> None:
        for queue in self._subscribers.get(channel, []):
            queue.put_nowait(message)

    async def subscribe(self, channel: str, callback) -> None:
        queue: asyncio.Queue[str] = asyncio.Queue()
        self._subscribers.setdefault(channel, []).append(queue)
        task = asyncio.create_task(self._pump(queue, callback))
        self._pump_tasks.append(task)

    @staticmethod
    async def _pump(queue: "asyncio.Queue[str]", callback) -> None:
        while True:
            message = await queue.get()
            result = callback(message)
            if inspect.isawaitable(result):
                await result

    # -------------------------------------------------------------- lifecycle --
    async def close(self) -> None:
        """Cancel pump tasks and drop subscriptions (idempotent)."""
        for task in self._pump_tasks:
            task.cancel()
        await asyncio.gather(*self._pump_tasks, return_exceptions=True)
        self._pump_tasks.clear()
        self._subscribers.clear()
