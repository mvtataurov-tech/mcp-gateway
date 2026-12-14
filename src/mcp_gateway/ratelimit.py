"""Distributed rate limit (fixed window) по client_id (+ namespace сервиса).

Redis — общий счётчик для всех реплик K8s; без Redis — in-process fallback
(точность падает до одной реплики, но интерфейс тот же). Окно фиксированное:
ключ содержит номер окна ``now // window_seconds``, счётчик сбрасывается сам.

``namespace`` (имя сервиса) включается в ключ: лимиты разных сервисов не
засчитываются друг другу — вызывающий с исчерпанным лимитом на billing всё
ещё может ходить в crm.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_KEY_PREFIX = "mcp-gw:rl:"


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after: float  # секунд до конца окна (0 если разрешено и лимит не исчерпан)


class RateLimiter:
    """Fixed-window limiter: ``check(subject)`` на каждый вызов вниз."""

    def __init__(
        self,
        *,
        limit: int = 120,
        window_seconds: float = 60.0,
        redis: Any | None = None,
        namespace: str = "",
    ) -> None:
        self._limit = limit
        self._window = max(1.0, window_seconds)
        self._redis = redis
        # Префикс ключа: "billing:" при per-service limiter'е, иначе пустой.
        self._ns_prefix = f"{namespace}:" if namespace else ""
        self._lock = asyncio.Lock()
        # subject → (count, reset_at monotonic) — memory fallback.
        self._memory: dict[str, tuple[int, float]] = {}

    async def check(self, subject: str) -> RateLimitResult:
        if self._redis is not None:
            return await self._check_redis(subject)
        return await self._check_memory(subject)

    async def _check_redis(self, subject: str) -> RateLimitResult:
        window_id = int(time.time() // self._window)
        key = f"{_KEY_PREFIX}{self._ns_prefix}{window_id}:{subject}"
        count = int(await self._redis.incr(key))
        if count == 1:
            await self._redis.expire(key, int(self._window) + 1)
        ttl_raw = await self._redis.ttl(key)
        retry_after = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and ttl_raw > 0 else 0.0
        allowed = count <= self._limit
        return RateLimitResult(
            allowed=allowed,
            remaining=max(0, self._limit - count),
            retry_after=retry_after if not allowed else 0.0,
        )

    async def _check_memory(self, subject: str) -> RateLimitResult:
        now = time.monotonic()
        key = f"{self._ns_prefix}{subject}"
        async with self._lock:
            count, reset_at = self._memory.get(key, (0, now + self._window))
            if now >= reset_at:
                count, reset_at = 0, now + self._window
            count += 1
            self._memory[key] = (count, reset_at)
        allowed = count <= self._limit
        return RateLimitResult(
            allowed=allowed,
            remaining=max(0, self._limit - count),
            retry_after=max(0.0, reset_at - now) if not allowed else 0.0,
        )
