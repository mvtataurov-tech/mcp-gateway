""":class:`RedisStateStore` — multi-pod StateStore implementation (week 12).

Key layout (all namespaced under ``settings.redis_key_prefix``):

  * ``{prefix}registry``            — HASH name → ServerRecord JSON;
  * ``{prefix}toolcache:{server}``  — STRING tools JSON with ``EX ttl``;
  * ``{prefix}ratelimit:{key}``     — ZSET member → timestamp (sliding window);
  * ``{prefix}lock:{name}``         — STRING token via ``SET NX EX``;
  * pub/sub channels are used as-is.

Implementation notes:
  * the rate limiter runs one pipeline: prune old scores → add current hit →
    read cardinality → refresh key expiry (atomic round-trip);
  * locks use ``SET key token NX EX ttl`` — the TTL is the crash-safety net
    (a dead pod's lock expires instead of blocking forever);
  * :meth:`subscribe` spawns a pump task per subscription that iterates
    ``pubsub.listen()`` and dispatches to sync or async callbacks; tasks are
    cancelled in :meth:`close`.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
import uuid

import redis.asyncio as aioredis
import structlog

from core.config import Settings
from core.state_store.base import Service, ToolList

logger = structlog.get_logger("mcp_gateway.state_store.redis")


class RedisStateStore:
    """Redis-backed shared state store for multi-pod deployments."""

    def __init__(self, redis_client, settings: Settings) -> None:
        self._redis = redis_client
        self._prefix = settings.redis_key_prefix
        self._pump_tasks: list[asyncio.Task[None]] = []

    @classmethod
    async def create(cls, settings: Settings) -> "RedisStateStore":
        """Build the store from settings and fail fast on an unreachable Redis.

        ``redis_url`` presence is validated by :func:`create_state_store`.
        """
        client = aioredis.from_url(settings.redis_url, decode_responses=True)
        store = cls(client, settings)
        await client.ping()  # fail fast on a bad URL / unreachable instance
        logger.info("state_store.redis.connected", url=str(settings.redis_url))
        return store

    # ------------------------------------------------------------- registry --
    def _registry_key(self) -> str:
        return f"{self._prefix}registry"

    async def get_registry(self) -> dict[str, Service]:
        raw = await self._redis.hgetall(self._registry_key())
        return {name: Service.model_validate_json(payload) for name, payload in raw.items()}

    async def set_service(self, service: Service) -> None:
        await self._redis.hset(self._registry_key(), service.name, service.model_dump_json())

    async def remove_service(self, name: str) -> None:
        removed = await self._redis.hdel(self._registry_key(), name)
        if removed:
            logger.debug("state_store.redis.service_removed", server=name)

    # ------------------------------------------------------------ tool cache --
    def _toolcache_key(self, server_name: str) -> str:
        return f"{self._prefix}toolcache:{server_name}"

    async def get_tool_cache(self, server_name: str) -> ToolList | None:
        raw = await self._redis.get(self._toolcache_key(server_name))
        return json.loads(raw) if raw is not None else None

    async def set_tool_cache(self, server_name: str, tools: ToolList, ttl: int) -> None:
        await self._redis.set(self._toolcache_key(server_name), json.dumps(tools), ex=ttl)

    async def invalidate_tool_cache(self, server_name: str) -> None:
        await self._redis.delete(self._toolcache_key(server_name))

    # ------------------------------------------------------------ rate limit --
    async def check_rate_limit(self, key: str, limit: int, window: int) -> bool:
        """Sliding-window counter in a ZSET (one atomic pipeline round-trip)."""
        rl_key = f"{self._prefix}ratelimit:{key}"
        now = time.time()
        member = f"{now}-{uuid.uuid4().hex}"  # unique even for same-tick hits
        pipe = self._redis.pipeline()
        pipe.zremrangebyscore(rl_key, "-inf", now - window)
        pipe.zadd(rl_key, {member: now})
        pipe.zcard(rl_key)
        pipe.expire(rl_key, int(window) + 1)
        results = await pipe.execute()
        count = int(results[2])
        return count <= limit

    # ----------------------------------------------------------------- locks --
    def _lock_key(self, name: str) -> str:
        return f"{self._prefix}lock:{name}"

    async def acquire_lock(self, name: str, ttl: int) -> bool:
        acquired = await self._redis.set(
            self._lock_key(name), uuid.uuid4().hex, nx=True, ex=ttl
        )
        return bool(acquired)

    async def release_lock(self, name: str) -> None:
        await self._redis.delete(self._lock_key(name))

    # --------------------------------------------------------------- pub/sub --
    async def publish(self, channel: str, message: str) -> None:
        await self._redis.publish(channel, message)

    async def subscribe(self, channel: str, callback) -> None:
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(channel)
        task = asyncio.create_task(self._pump(pubsub, callback))
        self._pump_tasks.append(task)

    @staticmethod
    async def _pump(pubsub, callback) -> None:
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue  # subscription confirmations & the like
                result = callback(message["data"])
                if inspect.isawaitable(result):
                    await result
        finally:
            with contextlib.suppress(Exception):
                await pubsub.close()

    # -------------------------------------------------------------- lifecycle --
    async def close(self) -> None:
        """Cancel pump tasks and close the client connection (idempotent)."""
        for task in self._pump_tasks:
            task.cancel()
        await asyncio.gather(*self._pump_tasks, return_exceptions=True)
        self._pump_tasks.clear()
        await self._redis.aclose()
