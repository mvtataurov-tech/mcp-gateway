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
    """Три состояния: closed → open (порог ошибок) → half_open (probe).

    Thundering herd в half_open: переход open → half_open и захват probe-флага
    атомарны под ``asyncio.Lock`` (по смыслу — CAS: состояние меняется вместе
    с меткой «probe запущен»). Ровно один запрос проходит как probe; остальные
    параллельные получают CircuitOpenError, пока probe не завершится.
    """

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
        # FIX: race condition — проверка состояния и переходы open → half_open /
        # half_open → open теперь атомарны под asyncio.Lock; в half_open
        # пропускается ровно один probe (_probe_in_flight), остальные запросы
        # получают CircuitOpenError вместо лавины параллельных проб на упавший
        # downstream.
        self._lock = asyncio.Lock()
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        return self._state

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        is_probe = False
        async with self._lock:  # FIX: атомарная проверка состояния + переход
            now = time.monotonic()
            if self._state == "open":
                elapsed = now - self._opened_at
                if elapsed < self._recovery_timeout:
                    raise CircuitOpenError(self.name, self._recovery_timeout - elapsed)
                self._state = "half_open"
                logger.info("Circuit breaker '%s': half_open probe", self.name)
            if self._state == "half_open":
                # FIX: в half_open разрешён ровно один одновременный probe;
                # остальные параллельные запросы получают CircuitOpenError,
                # пока probe не даст ответ.
                if self._probe_in_flight:
                    raise CircuitOpenError(self.name, self._recovery_timeout)
                self._probe_in_flight = True
                is_probe = True

        try:
            result = await fn()
        except BaseException as exc:
            async with self._lock:  # FIX: учёт результата тоже атомарен
                # FIX(thundering herd): флаг снимает ТОЛЬКО сам probe. Без этой
                # проверки «поздний» запрос, зашедший в closed до перехода
                # breaker'а в half_open, снял бы чужой probe-флаг — и следующие
                # параллельные вызовы запустили бы лавину проб на упавший
                # downstream.
                if is_probe:
                    self._probe_in_flight = False
                # FIX(cancelled-probe): CancelledError — BaseException, не
                # Exception: отмена probe-задачи (shutdown/timeout вызывающего)
                # не является отказом downstream и не считается ошибкой. Флаг
                # уже снят выше, поэтому breaker остаётся в half_open и
                # следующий вызов снова станет probe'ом — флаг больше не
                # зависает навсегда.
                if isinstance(exc, Exception):
                    self._failures += 1
                    if self._state == "half_open" or self._failures >= self._failure_threshold:
                        self._state = "open"
                        self._opened_at = time.monotonic()
                        logger.warning(
                            "Circuit breaker '%s' → open (failures=%d)", self.name, self._failures
                        )
            raise
        else:
            async with self._lock:  # FIX: сброс состояния тоже атомарен
                if is_probe:
                    self._probe_in_flight = False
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
    # FIX: attempts < 0 → range(attempts + 1) пуст, fn не вызывался и падало
    # на assert last; нормализуем до 0 (минимум один вызов fn без повторов).
    attempts = max(0, attempts)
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
                logger.debug(
                    "retry_async: попытка %d/%d, sleep %.1fs", attempt + 1, attempts, delay
                )
                await asyncio.sleep(delay)
    assert last is not None  # недостижимо при attempts >= 0
    raise last
