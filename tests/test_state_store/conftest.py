"""Fixtures + a minimal in-memory Redis double for the state-store contract suite.

The same scenario set runs against both implementations via the parameterized
``store`` fixture (ids: memory / redis). The Redis side is driven by
:class:`FakeRedis` — an async stub implementing exactly the command subset used
by :class:`~core.state_store.redis.RedisStateStore`, injected by monkeypatching
``redis.asyncio.from_url``. TTL expiry in the fake is evaluated against
``time.time()`` so freezegun controls it identically to the memory store.

Week 13: the double learned ``SETEX``, ``HGET`` and ``register_script`` —
:class:`_FakeScript` implements the Lua scripts natively. Week 14 adds the
third script (``renew_lock.lua`` → compare-token + EXPIRE).
Real-Redis validation lives in ``test_redis.py`` / ``tests/test_distributed/``
(testcontainers).
"""

from __future__ import annotations

import asyncio
import time

import pytest
import redis.asyncio as aioredis

from core.config import Settings
from core.state_store import create_state_store


class _FakePipeline:
    """Collects commands and executes them against the FakeRedis on ``execute()``."""

    def __init__(self, server: FakeRedis) -> None:
        self._server = server
        self._ops: list[tuple] = []

    def zremrangebyscore(self, key, min_score, max_score):
        self._ops.append(("zremrangebyscore", key, min_score, max_score))
        return self

    def zadd(self, key, mapping):
        self._ops.append(("zadd", key, mapping))
        return self

    def zcard(self, key):
        self._ops.append(("zcard", key))
        return self

    def expire(self, key, seconds):
        self._ops.append(("expire", key, seconds))
        return self

    async def execute(self):
        results = []
        for op in self._ops:
            name = op[0]
            if name == "zremrangebyscore":
                results.append(await self._server.zremrangebyscore(op[1], op[2], op[3]))
            elif name == "zadd":
                results.append(await self._server.zadd(op[1], op[2]))
            elif name == "zcard":
                results.append(await self._server.zcard(op[1]))
            else:  # expire
                results.append(await self._server.expire(op[1], op[2]))
        return results


class _FakeScript:
    """Stand-in for ``redis.asyncio.client.Script``.

    Dispatches on the script source: ZADD → rate limiter, DEL → lock release,
    otherwise (EXPIRE-only) → lock renewal. Semantics are emulated natively
    against the fake's data structures.
    """

    def __init__(self, server: FakeRedis, lua: str) -> None:
        self._server = server
        self._lua = lua

    async def __call__(self, keys=None, args=None):
        keys = list(keys or [])
        args = list(args or [])
        if "ZADD" in self._lua:  # rate_limit.lua → {count, allowed}, server clock
            key = keys[0]
            now, window, limit, member = time.time(), float(args[0]), int(args[1]), str(args[2])
            await self._server.zremrangebyscore(key, "-inf", now - window)
            count = await self._server.zcard(key)
            if count >= limit:  # rejected hits are not recorded
                return [count, 0]
            await self._server.zadd(key, {member: now})
            await self._server.expire(key, int(window) + 1)
            return [count + 1, 1]
        key, token = keys[0], str(args[0])
        current = await self._server.get(key)
        if "DEL" in self._lua:  # release_lock.lua → compare-and-delete
            if current == token:
                await self._server.delete(key)
                return 1
            return 0
        # renew_lock.lua → compare-token + EXPIRE (leader heartbeat)
        ttl = int(args[1])
        if current == token:
            self._server.strings[key] = (current, time.time() + ttl)
            return 1
        return 0


class _FakePubSub:
    """Queue-backed pubsub double; emits one subscribe-confirmation frame first."""

    def __init__(self, server: FakeRedis) -> None:
        self._server = server
        self._queue: asyncio.Queue | None = None

    async def subscribe(self, *channels):
        self._queue = asyncio.Queue()
        for channel in channels:
            self._server._subscribers.setdefault(channel, []).append(self._queue)
        # redis-py surfaces a confirmation frame through get_message() — the store's
        # pump must skip non-"message" frames.
        await self._queue.put(
            {"type": "subscribe", "pattern": None, "channel": channels[0], "data": 1}
        )

    async def get_message(self, timeout: float = 0.0):
        try:
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None

    async def aclose(self):
        if self._queue is None:
            return
        for queues in self._server._subscribers.values():
            if self._queue in queues:
                queues.remove(self._queue)


class FakeRedis:
    """Async stub covering the Redis command subset used by RedisStateStore."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, tuple[str, float | None]] = {}  # value → expires_at (time.time)
        self.zsets: dict[str, dict[str, float]] = {}  # key → member → score
        self.expiries: dict[str, float] = {}
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        self.closed = False

    # -- lifecycle ---------------------------------------------------------
    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self.closed = True

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    def pubsub(self, ignore_subscribe_messages: bool = True) -> _FakePubSub:
        return _FakePubSub(self)

    def register_script(self, lua: str) -> _FakeScript:
        return _FakeScript(self, lua)

    # -- strings -------------------------------------------------------------
    def _live_value(self, key: str) -> str | None:
        entry = self.strings.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.time() >= expires_at:
            del self.strings[key]
            return None
        return value

    async def get(self, key: str) -> str | None:
        return self._live_value(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and self._live_value(key) is not None:
            return None
        expires_at = time.time() + ex if ex is not None else None
        self.strings[key] = (value, expires_at)
        return True

    async def setex(self, key: str, seconds: int, value: str) -> bool:
        self.strings[key] = (value, time.time() + seconds)
        return True

    # -- hashes ---------------------------------------------------------------
    async def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def hget(self, key: str, field: str) -> str | None:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def hdel(self, key: str, *fields: str) -> int:
        bucket = self.hashes.get(key, {})
        removed = 0
        for field in fields:
            if bucket.pop(field, None) is not None:
                removed += 1
        return removed

    # -- sorted sets -------------------------------------------------------------
    async def zremrangebyscore(self, key: str, min_score, max_score) -> int:
        zset = self.zsets.get(key, {})
        lo = float("-inf") if min_score == "-inf" else float(min_score)
        hi = float("inf") if max_score == "+inf" else float(max_score)
        doomed = [member for member, score in zset.items() if lo <= score <= hi]
        for member in doomed:
            del zset[member]
        return len(doomed)

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def expire(self, key: str, seconds: int) -> bool:
        self.expiries[key] = time.time() + seconds
        return True

    # -- misc -------------------------------------------------------------------
    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if self.strings.pop(key, None) is not None:
                removed += 1
            if self.zsets.pop(key, None) is not None:
                removed += 1
            bucket = self.hashes.get(key)
            if bucket:
                bucket.clear()
                removed += 1
        return removed

    async def publish(self, channel: str, message: str) -> int:
        queues = self._subscribers.get(channel, [])
        for queue in queues:
            queue.put_nowait(
                {"type": "message", "pattern": None, "channel": channel, "data": message}
            )
        return len(queues)


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
async def make_store(monkeypatch, fake_redis):
    """Async factory: ``await make_store("memory" | "redis")``; closes all created stores."""
    created = []

    async def _make(mode: str = "memory", **overrides) -> object:
        settings = Settings(
            state_store_mode=mode,
            redis_url="redis://fake-redis:6379/0" if mode == "redis" else None,
            auth_enabled=False,
            tool_cache_enabled=False,
            **overrides,
        )
        if mode == "redis":
            monkeypatch.setattr(aioredis, "from_url", lambda url, **kwargs: fake_redis)
        store = await create_state_store(settings)
        created.append(store)
        return store

    yield _make
    for store in created:
        await store.close()


@pytest.fixture(params=["memory", "redis"])
async def store(request, make_store):
    """The contract-suite subject: one instance per implementation."""
    return await make_store(request.param)
