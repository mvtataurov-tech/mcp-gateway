"""Юнит-тесты backends (шаг B): TokenCache (noop/memory/redis) + RateLimiter
(disabled/local/redis) + фабрики с fail-fast без REDIS_URL.
"""

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from mcp_gateway.backends import (
    DisabledRateLimiter,
    LocalTokenBucketRateLimiter,
    MemoryTTLCache,
    NoopTokenCache,
    RedisRateLimiter,
    RedisTokenCache,
    build_rate_limiter_backend,
    build_token_cache,
    redis_required_by_backends,
)
from mcp_gateway.config import Settings

REDIS_URL = "redis://localhost:6379/0"


def _settings(**overrides: Any) -> Settings:
    # FIX: тесты backends не про auth; auth_enabled=False обходит валидатор
    # _validate_auth_jwks (auth_enabled=True без JWKS-URL требует dev_mode).
    return Settings(_env_file=None, auth_enabled=False, **overrides)  # type: ignore[call-arg]


class FakeRedisClient:
    """Мини-заглушка redis.asyncio для кэша и лимитера."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        # FIX(N5): поддержка SET … NX EX (лимитер создаёт ключ с TTL атомарно).
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, key: str, seconds: int) -> None:
        self.ttls[key] = seconds

    async def ttl(self, key: str) -> int:
        return self.ttls.get(key, -1)

    async def eval(self, script: str, numkeys: int, *args: object) -> int:
        # FIX(N5): семантика Lua-скрипта RedisRateLimiter — INCR + условный
        # EXPIRE (только при первом инкременте) единым атомарным сообщением.
        assert numkeys == 1
        key = str(args[0])
        ttl = int(args[1])  # type: ignore[call-overload]
        count = self.counters.get(key, 0) + 1
        self.counters[key] = count
        if count == 1:
            self.ttls[key] = ttl
        return count


# --- MemoryTTLCache -------------------------------------------------------------------


async def test_memory_cache_hit_and_miss() -> None:
    cache = MemoryTTLCache()
    assert await cache.get("k") is None  # miss
    await cache.set("k", "v", ttl_seconds=60)
    assert await cache.get("k") == "v"  # hit


async def test_memory_cache_ttl_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr("mcp_gateway.backends.time.monotonic", lambda: clock["now"])
    cache = MemoryTTLCache()
    await cache.set("k", "v", ttl_seconds=30)
    assert await cache.get("k") == "v"
    clock["now"] += 31
    assert await cache.get("k") is None  # TTL истёк → miss + удаление


async def test_memory_cache_bounded_eviction() -> None:
    cache = MemoryTTLCache(max_entries=3)
    for i in range(4):
        await cache.set(f"k{i}", f"v{i}", ttl_seconds=60)
    assert len(cache) == 3
    assert await cache.get("k0") is None  # самая старая вытеснена
    # FIX: опечатка в ассерте — записывалось f"v{i}", значит для k3 ожидается "v3".
    assert await cache.get("k3") == "v3"


async def test_memory_cache_lru_touch_on_get() -> None:
    cache = MemoryTTLCache(max_entries=2)
    await cache.set("a", "1", ttl_seconds=60)
    await cache.set("b", "2", ttl_seconds=60)
    assert await cache.get("a") == "1"  # touch a → b становится LRU-кандидатом
    await cache.set("c", "3", ttl_seconds=60)
    assert await cache.get("a") == "1"
    assert await cache.get("b") is None


async def test_memory_cache_delete() -> None:
    cache = MemoryTTLCache()
    await cache.set("k", "v", ttl_seconds=60)
    await cache.delete("k")
    assert await cache.get("k") is None


# --- NoopTokenCache ---------------------------------------------------------------------


async def test_noop_cache_never_hits() -> None:
    cache = NoopTokenCache()
    await cache.set("k", "v", ttl_seconds=60)
    assert await cache.get("k") is None
    await cache.delete("k")  # не падает


# --- RedisTokenCache (fake client) ---------------------------------------------------------


async def test_redis_cache_uses_prefix_and_delete() -> None:
    fake = FakeRedisClient()
    cache = RedisTokenCache(client=fake)
    await cache.set("k", "v", ttl_seconds=60)
    assert "mcp-gw:tx:k" in fake.store
    assert await cache.get("k") == "v"
    await cache.delete("k")
    assert await cache.get("k") is None


# --- Rate limiters ---------------------------------------------------------------------------


async def test_disabled_limiter_always_allows() -> None:
    limiter = DisabledRateLimiter()
    for _ in range(10):
        decision = await limiter.allow("agent-1", limit=1, window_seconds=60)
        assert decision.allowed is True


async def test_local_token_bucket_blocks_after_capacity() -> None:
    limiter = LocalTokenBucketRateLimiter()
    decisions = [await limiter.allow("k", limit=3, window_seconds=60.0) for _ in range(4)]
    assert [d.allowed for d in decisions] == [True, True, True, False]
    assert decisions[0].remaining == 2
    assert decisions[-1].retry_after > 0


async def test_local_token_bucket_refills() -> None:
    limiter = LocalTokenBucketRateLimiter()
    assert (await limiter.allow("k", limit=1, window_seconds=0.05)).allowed is True
    assert (await limiter.allow("k", limit=1, window_seconds=0.05)).allowed is False
    await asyncio.sleep(0.06)  # refill = 20 токенов/сек → токен снова есть
    assert (await limiter.allow("k", limit=1, window_seconds=0.05)).allowed is True


async def test_local_limiter_is_per_pod() -> None:
    """Две реплики — два независимых bucket'а: это per-pod семантика."""
    pod_a = LocalTokenBucketRateLimiter()
    pod_b = LocalTokenBucketRateLimiter()
    assert (await pod_a.allow("agent-1", limit=1, window_seconds=60)).allowed is True
    assert (await pod_a.allow("agent-1", limit=1, window_seconds=60)).allowed is False
    # Вторая реплика не знает про лимит первой.
    assert (await pod_b.allow("agent-1", limit=1, window_seconds=60)).allowed is True


async def test_redis_limiter_windowed_key() -> None:
    fake = FakeRedisClient()
    limiter = RedisRateLimiter(client=fake)
    decisions = [
        await limiter.allow("billing:agent-9", limit=2, window_seconds=60.0) for _ in range(3)
    ]
    assert [d.allowed for d in decisions] == [True, True, False]
    key = next(iter(fake.counters))
    assert key.startswith("mcp-gw:rl:") and "billing:agent-9" in key
    assert fake.ttls[key] == 61  # окно + 1 секунда запаса


# --- Фабрики -----------------------------------------------------------------------------------


def test_build_token_cache_by_backend() -> None:
    assert isinstance(build_token_cache(_settings(token_cache_backend="none")), NoopTokenCache)
    memory = build_token_cache(_settings(token_cache_backend="memory"))
    assert isinstance(memory, MemoryTTLCache)
    redis_cache = build_token_cache(_settings(token_cache_backend="redis", redis_url=REDIS_URL))
    assert isinstance(redis_cache, RedisTokenCache)


def test_build_rate_limiter_by_backend() -> None:
    assert isinstance(
        build_rate_limiter_backend(_settings(rate_limit_backend="off")), DisabledRateLimiter
    )
    assert isinstance(
        build_rate_limiter_backend(_settings(rate_limit_backend="local")),
        LocalTokenBucketRateLimiter,
    )
    redis_limiter = build_rate_limiter_backend(
        _settings(rate_limit_backend="redis", redis_url=REDIS_URL)
    )
    assert isinstance(redis_limiter, RedisRateLimiter)


def test_redis_backend_without_url_fail_fast() -> None:
    """Пункт 7 ТЗ: backend=redis без REDIS_URL — падение на старте."""
    with pytest.raises(ValidationError, match="REDIS_URL"):
        _settings(token_cache_backend="redis")
    with pytest.raises(ValidationError, match="REDIS_URL"):
        _settings(rate_limit_backend="redis")


def test_factory_guard_even_without_validator() -> None:
    """model_construct обходит валидатор — фабрика обязана защищаться сама."""
    settings = Settings.model_construct(
        token_cache_backend="redis", redis_url=None, rate_limit_backend="local"
    )
    with pytest.raises(ValueError, match="REDIS_URL"):
        build_token_cache(settings)


def test_redis_required_by_backends() -> None:
    assert redis_required_by_backends(_settings()) is False  # memory/local baseline
    assert (
        redis_required_by_backends(_settings(token_cache_backend="redis", redis_url=REDIS_URL))
        is True
    )
    assert (
        redis_required_by_backends(_settings(rate_limit_backend="redis", redis_url=REDIS_URL))
        is True
    )
