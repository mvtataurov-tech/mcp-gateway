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

import logging
from dataclasses import dataclass
from typing import Literal

from .backends import (
    LocalTokenBucketRateLimiter,
    RateLimiterBackend,
    RedisRateLimiter,
)
from .metrics import MetricsRegistry
from .resp_client import RespError

logger = logging.getLogger(__name__)

# Ошибки backend'а лимитера, которые обрабатываются политикой on_error (N6).
_BACKEND_ERRORS = (ConnectionError, RespError, TimeoutError, OSError)


class RateLimitBackendError(RuntimeError):
    """FIX(N6): backend лимитера недоступен при политике fail_closed.

    Лимитер — граница безопасности: если счётчик не проверить, вызов не
    пропускаем молча, а возвращаем вызывающему понятную ошибку.
    """

    def __init__(self, subject: str) -> None:
        super().__init__(
            f"Rate limit backend недоступен для {subject}; вызов отклонён "
            "(MCP_RATE_LIMIT_ON_ERROR=fail_closed). Проверьте доступность "
            "Redis или переключите политику на fail_open (осознанно)."
        )
        self.subject = subject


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
        on_error: Literal["fail_closed", "fail_open"] = "fail_closed",
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._limit = limit
        # FIX: clamp до 1.0 ломал суб-секундные окна (см. backends.allow);
        # fallback 1.0 остаётся только для неположительного окна.
        self._window = window_seconds if window_seconds > 0 else 1.0
        # Префикс ключа: "billing:" при per-service лимитере, иначе пустой.
        self._ns_prefix = f"{namespace}:" if namespace else ""
        # FIX(N6): явная политика при сбое backend'а (дефолт fail_closed).
        self._on_error = on_error
        self._metrics = metrics
        if backend is not None:
            self._backend: RateLimiterBackend = backend
        elif redis is not None:
            # Legacy-путь (неделя 2): клиент передан напрямую → Redis-ветка.
            self._backend = RedisRateLimiter(client=redis)
        else:
            self._backend = LocalTokenBucketRateLimiter()

    async def check(self, subject: str) -> RateLimitResult:
        try:
            decision = await self._backend.allow(
                f"{self._ns_prefix}{subject}", self._limit, self._window
            )
        except _BACKEND_ERRORS as exc:
            # FIX(N6): деградация явная и конфигурируемая, не молчаливая.
            if self._on_error == "fail_open":
                logger.warning(
                    "Rate limit backend недоступен (%s); пропускаю вызов %s "
                    "(MCP_RATE_LIMIT_ON_ERROR=fail_open)",
                    exc,
                    subject,
                )
                if self._metrics is not None:
                    self._metrics.incr("rate_limit_backend_errors_total")
                return RateLimitResult(allowed=True, remaining=self._limit, retry_after=0.0)
            logger.error("Rate limit backend недоступен (%s); вызов %s отклонён", exc, subject)
            if self._metrics is not None:
                self._metrics.incr("rate_limit_backend_errors_total")
            raise RateLimitBackendError(subject) from exc
        return RateLimitResult(
            allowed=decision.allowed,
            remaining=decision.remaining,
            retry_after=decision.retry_after,
        )
