""":class:`InMemoryStateStore` — single-pod StateStore implementation.

Design notes:
  * registry lives in a plain dict guarded by an ``asyncio.Lock`` (the whole
    gateway is one event loop, so the lock only serialises coroutines);
  * tool-cache entries are ``(expires_at, tools)`` tuples with lazy pruning —
    expiry is checked against :func:`time.time` (freezegun-friendly, unlike
    ``cachetools.TTLCache`` whose default timer is monotonic);
  * rate limiting is a sliding window: a deque of timestamps per key,
    pruned on every check;
  * locks are one ``asyncio.Lock`` per name with token/expiry bookkeeping:
    - ``acquire_lock`` is non-blocking (probe + acquire, no await in between —
      race-free under a single loop); a lock whose TTL elapsed without
      renewal is treated as orphaned and force-released for the taker-over;
    - ``renew_lock`` extends the expiry while the token is held AND the lease
      has not elapsed (leader heartbeat) — an expired lease fails renewal,
      mirroring the Redis compare-token script where an expired key no longer
      matches; unknown tokens return False;
  * pub/sub degrades to local :class:`asyncio.Queue` pump tasks purely for
    interface parity with the Redis store — messages never leave the process.
    This also makes multi-pod election tests possible in-process: N electors
    sharing one store instance coordinate through the same lock table.

Known limitation (protocol-inherent): ``release_lock(name)`` is name-scoped,
so a *zombie* leader that resumes after its TTL-steal could release the new
holder's lock. Mitigated in practice: a steal only happens after ``ttl``
seconds without renewal, i.e. the holder was already declared dead.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections import deque

import structlog

from core.config import Settings
from core.state_store.base import Service, ToolList

logger = structlog.get_logger("mcp_gateway.state_store.memory")

_DEFAULT_PREFIX = "mcp-gw:"


class InMemoryStateStore:
    """Process-local state store for single-pod deployments."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings
        prefix = settings.redis_key_prefix if settings is not None else _DEFAULT_PREFIX
        self._events_channel = f"{prefix}events"
        # registry -----------------------------------------------------------------
        self._registry_lock = asyncio.Lock()
        self._registry: dict[str, Service] = {}
        # tool cache: server_name -> (expires_at_epoch_s, tools)
        self._tool_cache: dict[str, tuple[float, ToolList]] = {}
        # rate limiting: key -> deque of hit timestamps (epoch seconds)
        self._rate_windows: dict[str, deque[float]] = {}
        # locks: name -> asyncio.Lock + owner token + expiry (guard for lazy creation)
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_tokens: dict[str, str] = {}
        self._lock_expiry: dict[str, float] = {}
        self._lock_guard = asyncio.Lock()
        # pub/sub: channel -> subscriber queues + pump tasks
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        self._pump_tasks: list[asyncio.Task[None]] = []

    def events_channel(self) -> str:
        return self._events_channel

    # ------------------------------------------------------------- registry --
    async def get_registry(self) -> dict[str, Service]:
        return dict(self._registry)

    async def set_service(self, service: Service) -> None:
        async with self._registry_lock:
            self._registry[service.name] = service
        await self.publish(
            self._events_channel,
            json.dumps({"type": "registry_changed", "service": service.name}),
        )

    async def remove_service(self, name: str) -> None:
        async with self._registry_lock:
            removed = self._registry.pop(name, None)
        if removed is not None:
            logger.debug("state_store.memory.service_removed", server=name)
        await self.publish(
            self._events_channel,
            json.dumps({"type": "registry_changed", "service": name}),
        )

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
        await self.publish(
            self._events_channel,
            json.dumps({"type": "cache_invalidated", "server": server_name}),
        )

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
        now = time.time()
        async with self._lock_guard:
            lock = self._locks.get(name)
            if lock is not None and lock.locked():
                if self._lock_expiry.get(name, 0.0) > now:
                    return False  # held by a live holder (renewing within TTL)
                # TTL elapsed without renewal → the holder is dead; force-release
                # the orphan on this single event loop and take it over.
                lock.release()
            if lock is None:
                lock = self._locks[name] = asyncio.Lock()
            await lock.acquire()  # fast path: no suspension when unlocked
            self._lock_tokens[name] = uuid.uuid4().hex
            self._lock_expiry[name] = now + ttl
            return True

    async def renew_lock(self, name: str, ttl: int) -> bool:
        async with self._lock_guard:
            if name not in self._lock_tokens:
                return False  # never held here (or already released/stolen)
            if self._lock_expiry.get(name, 0.0) <= time.time():
                return False  # lease elapsed — ownership is no longer verifiable
            self._lock_expiry[name] = time.time() + ttl
            return True

    async def release_lock(self, name: str) -> None:
        async with self._lock_guard:
            token = self._lock_tokens.pop(name, None)
            self._lock_expiry.pop(name, None)
            lock = self._locks.get(name)
            if token is not None and lock is not None and lock.locked():
                lock.release()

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
