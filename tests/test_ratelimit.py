"""RateLimiter-адаптер: local (token bucket) и Redis (FakeRedis) ветки.

Backend выбирается автоматически: redis=клиент → RedisRateLimiter,
иначе LocalTokenBucketRateLimiter (per-pod, дефолт backend=local).
"""

from typing import Any

from mcp_gateway.ratelimit import RateLimiter


class FakeRedis:
    """Мини-заглушка redis.asyncio: set/incr/expire/ttl + eval (Lua-лимитер)."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        # FIX(N5): SET … NX EX — атомарное создание ключа с TTL.
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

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


async def test_local_limit_blocks_after_threshold() -> None:
    limiter = RateLimiter(limit=3, window_seconds=60.0)
    results = [await limiter.check("agent-1") for _ in range(4)]

    assert [r.allowed for r in results] == [True, True, True, False]
    assert results[0].remaining == 2
    assert results[-1].retry_after > 0


async def test_local_window_refills() -> None:
    limiter = RateLimiter(limit=1, window_seconds=0.05)
    first = await limiter.check("agent-1")
    second = await limiter.check("agent-1")
    assert (first.allowed, second.allowed) == (True, False)

    import asyncio

    await asyncio.sleep(0.06)
    third = await limiter.check("agent-1")
    assert third.allowed is True


async def test_redis_branch_uses_windowed_key() -> None:
    fake: Any = FakeRedis()
    limiter = RateLimiter(limit=2, window_seconds=60.0, redis=fake)

    first = await limiter.check("agent-9")
    second = await limiter.check("agent-9")
    third = await limiter.check("agent-9")

    assert (first.allowed, second.allowed, third.allowed) == (True, True, False)
    # Ключ содержит subject и номер окна; expire выставлен на первый инкремент.
    keys = list(fake.counters.keys())
    assert len(keys) == 1
    assert keys[0].startswith("mcp-gw:rl:") and "agent-9" in keys[0]
    assert fake.ttls[keys[0]] == 61


async def test_different_subjects_independent() -> None:
    limiter = RateLimiter(limit=1, window_seconds=60.0)
    assert (await limiter.check("a")).allowed is True
    assert (await limiter.check("b")).allowed is True
    assert (await limiter.check("a")).allowed is False
