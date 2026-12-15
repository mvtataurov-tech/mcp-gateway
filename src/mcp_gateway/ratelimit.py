"""Rate limiter adapter: ``check(subject)`` с зашитыми limit/window/namespace.

Backend (где живёт счётчик) выбирается вызывающей стороной / фабрикой backends:
  * LocalTokenBucketRateLimiter — per-pod (дефолт, RATE_LIMIT_BACKEND=local);
    защищает процесс, но НЕ является точным глобальным boundary:
    effective global limit ≈ local_limit × replicas (docs/state-backends.md);
  * RedisRateLimiter — distributed fixed window (RATE_LIMIT_BACKEND=redis).

``namespace`` (имя сервиса) включается в ключ: лимиты разных сервисов не
засчитываются друг другу — вызывающий с исчерпанным лимитом на billing всё
ещё может ходить в crm. RateLimitResult оставлен для совместимости
downstream/executor (раньше это был единственный класс модуля).
"""

from dataclasses import dataclass

from .backends import (
    LocalTokenBucketRateLimiter,
    RateLimiterBackend,
    RedisRateLimiter,
)


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after: float  # секунд до конца окна/пополнения (0 если разрешено)


class RateLimiter:
    """Адаптер фиксированного лимита: ``check(subject)`` на каждый вызов вниз."""

    def __init__(
        self,
        *,
        limit: int = 120,
        window_seconds: float = 60.0,
        redis: object | None = None,
        namespace: str = "",
        backend: RateLimiterBackend | None = None,
    ) -> None:
        self._limit = limit
        # FIX: clamp до 1.0 ломал суб-секундные окна (см. backends.allow);
        # fallback 1.0 остаётся только для неположительного окна.
        self._window = window_seconds if window_seconds > 0 else 1.0
        # Префикс ключа: "billing:" при per-service лимитере, иначе пустой.
        self._ns_prefix = f"{namespace}:" if namespace else ""
        if backend is not None:
            self._backend: RateLimiterBackend = backend
        elif redis is not None:
            # Legacy-путь (неделя 2): клиент передан напрямую → Redis-ветка.
            self._backend = RedisRateLimiter(client=redis)
        else:
            self._backend = LocalTokenBucketRateLimiter()

    async def check(self, subject: str) -> RateLimitResult:
        decision = await self._backend.allow(
            f"{self._ns_prefix}{subject}", self._limit, self._window
        )
        return RateLimitResult(
            allowed=decision.allowed,
            remaining=decision.remaining,
            retry_after=decision.retry_after,
        )
