"""Circuit breaker + retry с экспоненциальным backoff (кастомный слой).

Применяются к обмену токенами и вызовам downstream-сервисов:
  * CircuitBreaker — не долбит IdP/сервис, когда тот уже падает
    (closed → open после N ошибок подряд; half-open probe через recovery_timeout);
  * retry_async — повторяет только транспортные ошибки (не HTTP 4xx/5xx).

State breaker'а — in-process: на несколько реплик допустимо расхождение
(каждая реплика independently открывает свой breaker), это не требует Redis.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CircuitOpenError(RuntimeError):
    """Breaker открыт — вызов не отправлялся."""

    def __init__(self, name: str, retry_after: float) -> None:
        super().__init__(f"Circuit breaker '{name}' открыт; probe через ~{retry_after:.0f}s")
        self.name = name
        self.retry_after = retry_after


class CircuitBreaker:
    """Три состояния: closed → open (порог ошибок) → half_open (probe)."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        name: str = "service",
    ) -> None:
        self._failure_threshold = max(1, failure_threshold)
        self._recovery_timeout = recovery_timeout
        self.name = name
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0

    @property
    def state(self) -> str:
        return self._state

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        now = time.monotonic()
        if self._state == "open":
            elapsed = now - self._opened_at
            if elapsed < self._recovery_timeout:
                raise CircuitOpenError(self.name, self._recovery_timeout - elapsed)
            self._state = "half_open"
            logger.info("Circuit breaker '%s': half_open probe", self.name)

        try:
            result = await fn()
        except Exception:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self._failure_threshold:
                self._state = "open"
                self._opened_at = time.monotonic()
                logger.warning(
                    "Circuit breaker '%s' → open (failures=%d)", self.name, self._failures
                )
            raise
        else:
            if self._state != "closed":
                logger.info("Circuit breaker '%s' → closed", self.name)
            self._state = "closed"
            self._failures = 0
            return result

    def _on_failure(self) -> None:  # pragma: no cover — запасной хук для тестов
        self._failures += 1


def _is_retryable(exc: BaseException, retry_on: tuple[type[BaseException], ...]) -> bool:
    return isinstance(exc, retry_on)


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 2,
    base_delay: float = 0.5,
    retry_on: tuple[type[BaseException], ...] = (httpx.TransportError,),
) -> T:
    """Повторяет ``fn`` до ``attempts`` раз с экспоненциальной задержкой.

    Повторяются только ошибки из ``retry_on`` (по умолчанию — транспортные
    httpx); прикладные 4xx/5xx и TokenExchangeError всплывают сразу.
    """
    last: BaseException | None = None
    for attempt in range(attempts + 1):
        try:
            return await fn()
        except Exception as exc:
            if not _is_retryable(exc, retry_on):
                raise
            last = exc
            if attempt < attempts:
                delay = base_delay * (2**attempt)
                logger.debug("retry_async: попытка %d/%d, sleep %.1fs", attempt + 1, attempts, delay)
                await asyncio.sleep(delay)
    assert last is not None  # noqa: S101 — недостижимо при attempts >= 0
    raise last
