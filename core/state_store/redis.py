""":class:`RedisStateStore` — multi-pod StateStore implementation (weeks 12–14).

Key layout (all namespaced under ``settings.redis_key_prefix``)::

    {prefix}registry            HASH   field=service_name → ServerRecord JSON
    {prefix}tools:{server}      STRING tools JSON, TTL via SETEX
    {prefix}ratelimit:{key}     ZSET   member=request_id, score=timestamp
    {prefix}lock:{name}         STRING owner token via SET NX EX
    {prefix}events              PUB/SUB cross-pod notifications channel

Cross-pod synchronisation (week 13):
  * every write publishes an event on ``{prefix}events`` —
    ``{"type": "registry_changed", "service": ...}`` / ``{"type":
    "cache_invalidated", "server": ...}``;
  * each pod subscribes at startup and keeps **local in-memory mirrors** of
    the registry and tool cache, refreshed by events (and by successful reads);
  * the pubsub pump reconnects on connection drops with exponential backoff.

Degradation matrix when Redis is unreachable (the gateway must not fall over):

  ============================  ==========================================
  operation                     behaviour
  ============================  ==========================================
  registry / tool-cache reads   fallback to the local mirror (synced via
                                pub/sub before the outage)
  writes                        mirrored locally, Redis write swallowed
  rate limit                    **fail-open** + ERROR alert (a limiter outage
                                must not brown out the gateway)
  locks                         **fail-closed** → False (background tasks
                                skip the round instead of double-running);
                                ``renew_lock`` → False demotes the leader
  ============================  ==========================================

Every failure is logged at ERROR and counted in ``redis_errors_total{operation}``.

Atomicity (Lua, EVALSHA with transparent EVAL fallback):
  * rate limiting — :mod:`lua_scripts/rate_limit.lua`: prune + add + count;
  * lock release — :mod:`lua_scripts/release_lock.lua`: compare-and-delete on
    the owner token (a pod can never release a re-acquired foreign lock);
  * lock renewal — :mod:`lua_scripts/renew_lock.lua`: compare-token + EXPIRE
    (leader heartbeat; returns 0 once ownership is lost).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

import redis.asyncio as aioredis
import structlog

from core.config import Settings
from core.observability import REDIS_ERRORS_TOTAL
from core.state_store.base import Service, ToolList

logger = structlog.get_logger("mcp_gateway.state_store.redis")

_LUA_DIR = Path(__file__).parent / "lua_scripts"
RATE_LIMIT_LUA = (_LUA_DIR / "rate_limit.lua").read_text(encoding="utf-8")
RELEASE_LOCK_LUA = (_LUA_DIR / "release_lock.lua").read_text(encoding="utf-8")
RENEW_LOCK_LUA = (_LUA_DIR / "renew_lock.lua").read_text(encoding="utf-8")

Sleeper = Callable[[float], Awaitable[None]]


class RedisStateStore:
    """Redis-backed shared state store for multi-pod deployments."""

    def __init__(
        self,
        redis_client,
        settings: Settings,
        *,
        sleeper: Sleeper = asyncio.sleep,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 30.0,
    ) -> None:
        self._redis = redis_client
        self._settings = settings
        self._prefix = settings.redis_key_prefix
        self._events_channel = f"{settings.redis_key_prefix}events"
        # reconnect tuning (sleeper injectable for deterministic tests)
        self._sleeper = sleeper
        self._backoff_base_s = backoff_base_s
        self._backoff_max_s = backoff_max_s
        # local mirrors: degraded-read fallback + fast reads
        self._local_registry: dict[str, Service] = {}
        self._local_tools: dict[str, tuple[float, ToolList]] = {}  # name → (expires_at, tools)
        self._lock_tokens: dict[str, str] = {}  # lock name → our owner token
        self._pump_tasks: list[asyncio.Task[None]] = []
        self._closing = False  # set by close(): pumps must not reconnect afterwards
        # Lua scripts — redis-py handles EVALSHA→EVAL fallback after SCRIPT FLUSH
        self._rate_limit_script = redis_client.register_script(RATE_LIMIT_LUA)
        self._release_lock_script = redis_client.register_script(RELEASE_LOCK_LUA)
        self._renew_lock_script = redis_client.register_script(RENEW_LOCK_LUA)

    @classmethod
    async def create(cls, settings: Settings) -> "RedisStateStore":
        """Build the store from settings and fail fast on an unreachable Redis.

        ``redis_url`` presence is validated by :func:`create_state_store`.
        """
        client = aioredis.from_url(settings.redis_url, decode_responses=True)
        store = cls(client, settings)
        await client.ping()  # fail fast on a bad URL / unreachable instance
        # Subscribe to the events channel at startup: local mirrors stay in sync
        # with every other pod's writes for the whole lifetime of the process.
        await store.subscribe(store._events_channel, store._handle_event)
        logger.info("state_store.redis.connected", url=str(settings.redis_url))
        return store

    # ------------------------------------------------------ failure accounting --
    def _fail(self, operation: str, exc: BaseException) -> None:
        """Single funnel for Redis failures: metric + ERROR log."""
        REDIS_ERRORS_TOTAL.labels(operation=operation).inc()
        logger.error("state_store.redis.operation_failed", operation=operation, reason=str(exc))

    # ------------------------------------------------------------- registry --
    def _registry_key(self) -> str:
        return f"{self._prefix}registry"

    async def get_registry(self) -> dict[str, Service]:
        try:
            raw = await self._redis.hgetall(self._registry_key())
        except Exception as exc:  # noqa: BLE001 — degraded read from the mirror
            self._fail("get_registry", exc)
            return dict(self._local_registry)
        registry = {name: Service.model_validate_json(payload) for name, payload in raw.items()}
        self._local_registry = registry  # refresh the mirror on every healthy read
        return registry

    async def set_service(self, service: Service) -> None:
        self._local_registry[service.name] = service  # mirror first — survives a dead Redis
        try:
            await self._redis.hset(self._registry_key(), service.name, service.model_dump_json())
        except Exception as exc:  # noqa: BLE001
            self._fail("set_service", exc)
        await self.publish(
            self._events_channel,
            json.dumps({"type": "registry_changed", "service": service.name}),
        )

    async def remove_service(self, name: str) -> None:
        self._local_registry.pop(name, None)
        removed = 0
        try:
            removed = await self._redis.hdel(self._registry_key(), name)
        except Exception as exc:  # noqa: BLE001
            self._fail("remove_service", exc)
        if removed:
            logger.debug("state_store.redis.service_removed", server=name)
        await self.publish(
            self._events_channel,
            json.dumps({"type": "registry_changed", "service": name}),
        )

    # ------------------------------------------------------------ tool cache --
    def _tools_key(self, server_name: str) -> str:
        return f"{self._prefix}tools:{server_name}"

    async def get_tool_cache(self, server_name: str) -> ToolList | None:
        try:
            raw = await self._redis.get(self._tools_key(server_name))
        except Exception as exc:  # noqa: BLE001 — degraded read from the mirror
            self._fail("get_tool_cache", exc)
            return self._local_tools_get(server_name)
        if raw is None:
            return None
        tools: ToolList = json.loads(raw)
        # Mirror for degraded reads; bounded by the configured TTL ceiling since
        # the remaining server-side TTL is unknown here.
        self._local_tools[server_name] = (time.time() + self._settings.tool_cache_ttl, tools)
        return tools

    def _local_tools_get(self, server_name: str) -> ToolList | None:
        entry = self._local_tools.get(server_name)
        if entry is None:
            return None
        expires_at, tools = entry
        return tools if expires_at > time.time() else None

    async def set_tool_cache(self, server_name: str, tools: ToolList, ttl: int) -> None:
        self._local_tools[server_name] = (time.time() + ttl, tools)
        try:
            await self._redis.setex(self._tools_key(server_name), ttl, json.dumps(tools))
        except Exception as exc:  # noqa: BLE001
            self._fail("set_tool_cache", exc)

    async def invalidate_tool_cache(self, server_name: str) -> None:
        self._local_tools.pop(server_name, None)
        try:
            await self._redis.delete(self._tools_key(server_name))
        except Exception as exc:  # noqa: BLE001
            self._fail("invalidate_tool_cache", exc)
        await self.publish(
            self._events_channel,
            json.dumps({"type": "cache_invalidated", "server": server_name}),
        )

    # ------------------------------------------------------------ rate limit --
    async def check_rate_limit(self, key: str, limit: int, window: int) -> bool:
        """Atomic sliding-window counter (Lua: prune + add + count)."""
        rl_key = f"{self._prefix}ratelimit:{key}"
        now = time.time()
        member = f"{now}-{uuid.uuid4().hex}"  # unique even for same-tick hits
        try:
            _, allowed = await self._rate_limit_script(keys=[rl_key], args=[now, window, limit, member])
            return bool(allowed)
        except Exception as exc:  # noqa: BLE001 — fail-open + alert
            self._fail("check_rate_limit", exc)
            return True

    # ----------------------------------------------------------------- locks --
    def _lock_key(self, name: str) -> str:
        return f"{self._prefix}lock:{name}"

    async def acquire_lock(self, name: str, ttl: int) -> bool:
        token = uuid.uuid4().hex
        try:
            acquired = await self._redis.set(self._lock_key(name), token, nx=True, ex=ttl)
        except Exception as exc:  # noqa: BLE001 — fail-closed
            self._fail("acquire_lock", exc)
            return False  # background tasks skip the round instead of double-running
        if not acquired:
            return False
        self._lock_tokens[name] = token  # remember ownership for renew/release
        return True

    async def renew_lock(self, name: str, ttl: int) -> bool:
        """Heartbeat: extend the TTL while our token still owns the lock."""
        token = self._lock_tokens.get(name)
        if token is None:
            logger.debug("state_store.redis.renew_without_token", lock=name)
            return False
        try:
            renewed = await self._renew_lock_script(keys=[self._lock_key(name)], args=[token, ttl])
        except Exception as exc:  # noqa: BLE001 — Redis down → ownership unverifiable
            self._fail("renew_lock", exc)
            return False
        if not renewed:
            # TTL expired or the lock was stolen → drop the stale token so the
            # next acquire starts from a clean slate.
            self._lock_tokens.pop(name, None)
            logger.warning("state_store.redis.lock_renewal_lost", lock=name)
            return False
        return True

    async def release_lock(self, name: str) -> None:
        token = self._lock_tokens.pop(name, None)
        if token is None:
            # We never held it (or already released): deleting blindly could
            # steal a lock re-acquired by another pod.
            logger.debug("state_store.redis.release_without_token", lock=name)
            return
        try:
            await self._release_lock_script(keys=[self._lock_key(name)], args=[token])
        except Exception as exc:  # noqa: BLE001 — TTL is the safety net
            self._fail("release_lock", exc)

    # --------------------------------------------------------------- pub/sub --
    def events_channel(self) -> str:
        return self._events_channel

    async def publish(self, channel: str, message: str) -> None:
        try:
            await self._redis.publish(channel, message)
        except Exception as exc:  # noqa: BLE001
            self._fail("publish", exc)

    async def subscribe(self, channel: str, callback: Callable) -> None:
        """Spawn a resilient pump task delivering ``channel`` messages to ``callback``."""
        task = asyncio.create_task(self._pump(channel, callback))
        self._pump_tasks.append(task)

    async def _make_pubsub(self, channel: str):
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(channel)
        return pubsub

    async def _pump(self, channel: str, callback: Callable) -> None:
        """Deliver messages with reconnect-on-drop and exponential backoff.

        A dropped connection surfaces either as an exception from ``listen()``
        or as a clean iterator end; both paths fall through to the backoff sleep
        and re-subscribe. The attempt counter resets on every delivered message.
        """
        attempt = 0
        while not self._closing:
            pubsub = None
            try:
                pubsub = await self._make_pubsub(channel)
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue  # subscription confirmations & the like
                    attempt = 0
                    result = callback(message["data"])
                    if inspect.isawaitable(result):
                        await result
            except Exception as exc:  # noqa: BLE001 — connection dropped / resubscribe failed
                self._fail("pubsub", exc)
                logger.warning("state_store.redis.pubsub_disconnected", channel=channel, reason=str(exc))
            finally:
                if pubsub is not None:
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()
            if self._closing:
                return
            delay = min(self._backoff_base_s * (2 ** attempt), self._backoff_max_s)
            attempt += 1
            logger.warning(
                "state_store.redis.pubsub_reconnecting",
                channel=channel,
                delay_s=delay,
                attempt=attempt,
            )
            await self._sleeper(delay)

    # ------------------------------------------------- cross-pod event handling --
    async def _handle_event(self, data: str) -> None:
        """Apply one ``{prefix}events`` payload to the local mirrors."""
        try:
            event = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            logger.warning("state_store.redis.event_malformed", raw=str(data)[:120])
            return
        kind = event.get("type")
        if kind == "registry_changed":
            await self._sync_service(event.get("service"))
        elif kind == "cache_invalidated":
            server = event.get("server")
            self._local_tools.pop(server, None)
            logger.debug("state_store.redis.cache_invalidated_event", server=server)
        else:
            logger.debug("state_store.redis.event_ignored", type=kind)

    async def _sync_service(self, name) -> None:
        """Re-read one service from the registry hash into the local mirror."""
        try:
            payload = await self._redis.hget(self._registry_key(), name)
        except Exception as exc:  # noqa: BLE001 — mirror stays stale until Redis returns
            self._fail("sync_service", exc)
            return
        if payload is not None:
            self._local_registry[name] = Service.model_validate_json(payload)
        else:
            self._local_registry.pop(name, None)  # the event was a removal

    # ---------------------------------------------------------------- health --
    async def is_healthy(self) -> bool:
        """PING with a 1s timeout — consumed by ``/readyz`` in redis mode."""
        try:
            await asyncio.wait_for(self._redis.ping(), timeout=1.0)
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail("is_healthy", exc)
            return False

    # -------------------------------------------------------------- lifecycle --
    async def close(self) -> None:
        """Close the client, then cancel pump tasks (idempotent).

        Order matters: cancelling a pump that is still inside ``subscribe()``
        on a pooled connection loses the cancellation (redis-py 8.2.x race)
        and the task never finishes. Closing the client first wakes any
        blocked subscribe/read with a ConnectionError; the ``_closing`` flag
        then stops the pump from reconnecting into another lost-cancellation
        window, so it exits on its own and cancellation only shortens the
        backoff sleep.
        """
        self._closing = True
        await self._redis.aclose()
        for task in self._pump_tasks:
            task.cancel()
        await asyncio.gather(*self._pump_tasks, return_exceptions=True)
        self._pump_tasks.clear()
