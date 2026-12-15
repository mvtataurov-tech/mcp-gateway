"""Circuit breaker + retry с экспоненциальным backoff (кастомный слой).

Применяются к обмену токенами и вызовам downstream-сервисов:
  * CircuitBreaker — не долбит IdP/сервис, когда тот уже падает
    (closed → open после N ошибок подряд; half-open probe через recovery_timeout);
  * retry_async — повторяет только транспортные ошибки (не HTTP 4xx/5xx);
  * CircuitBreakerRegistry — агрегация состояний всех breaker'ов процесса для
    readiness: /ready отдаёт 503, пока есть open-сервис без probe_due.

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

    @property
    def is_open(self) -> bool:
        """True, если breaker в состоянии open (вызовы отклоняются без probe)."""
        return self._state == "open"

    @property
    def probe_due(self) -> bool:
        """Open дольше recovery-окна — пора half-open probe.

        FIX(S3): переход open → half_open происходит только внутри ``call()``.
        Если pod выведен из балансировки (readiness видит open breaker),
        трафика нет — и без этого свойства /ready держал бы pod not-ready
        навсегда. probe_due позволяет registry считать такой breaker
        "восстанавливаемым": pod возвращается в ротацию, а следующий реальный
        вызов делает probe (при провале breaker снова открывается).
        """
        return (
            self._state == "open"
            and (time.monotonic() - self._opened_at) >= self._recovery_timeout
        )

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        async with self._lock:  # FIX: атомарная проверка состояния + переход
            now = time.monotonic()
            if self._state == "open":
                elapsed = now - self._opened_at
                if elapsed < self._recovery_timeout:
                    raise CircuitOpenError(self.name, self._recovery_timeout - elapsed)
                self._state = "half_open"
                logger.info("Circuit breaker '%s': half_open probe", self.name)
            if self._state == "half_open":
                # FIX: в half_open разрешён ровно один одновременный probe.
                if self._probe_in_flight:
                    raise CircuitOpenError(self.name, self._recovery_timeout)
                self._probe_in_flight = True

        try:
            result = await fn()
        except Exception:
            async with self._lock:  # FIX: учёт ошибки тоже атомарен
                self._probe_in_flight = False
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
                self._probe_in_flight = False
                if self._state != "closed":
                    logger.info("Circuit breaker '%s' → closed", self.name)
                self._state = "closed"
                self._failures = 0
            return result

    def _on_failure(self) -> None:  # pragma: no cover — запасной хук для тестов
        self._failures += 1


class CircuitBreakerRegistry:
    """Агрегация состояний circuit breaker'ов для readiness (/ready).

    Breaker'ы регистрируются на старте (create_server / mount_services); все
    методы синхронные — await-точек внутри нет, поэтому безопасны и под
    event loop, и из потоков.

    FIX(S3): pod считается unhealthy, если есть хотя бы один breaker в состоянии
    open без истёкшего ``probe_due``: half_open — probe в полёте (сервис может
    восстанавливаться), а open с истёкшим окном означает, что pod можно вернуть
    в ротацию и allow ему самому сделать probe трафиком. /ready отдаёт 503 —
    Kubernetes выводит pod из балансировки, трафик уходит здоровым репликам.
    """

    def __init__(self) -> None:
        self._breakers: dict[str, CircuitBreaker] = {}

    def register(self, breaker: CircuitBreaker) -> CircuitBreaker:
        """Регистрирует breaker в реестре; возвращает его для chaining.

        Args:
            breaker: Breaker для отслеживания (ключуется по ``name``).

        Returns:
            Тот же экземпляр breaker'а.
        """
        self._breakers[breaker.name] = breaker
        return breaker

    def snapshot(self) -> dict[str, str]:
        """Снимок всех зарегистрированных breaker'ов: name → state."""
        return {name: breaker.state for name, breaker in self._breakers.items()}

    def unhealthy_breakers(self) -> list[str]:
        """Имена open-breaker'ов без истёкшего probe_due (сигнал not-ready)."""
        return [
            breaker.name
            for breaker in self._breakers.values()
            if breaker.is_open and not breaker.probe_due
        ]

    @property
    def is_healthy(self) -> bool:
        """True, если unhealthy-breaker'ов нет (pod может быть ready)."""
        return not self.unhealthy_breakers()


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
