"""Resilience primitives for downstream MCP calls.

Pure building blocks with **no dependency on the services layer** (the typed
upstream errors live in ``services/downstream_client`` and subclass nothing
here), which keeps imports acyclic:

  * :class:`CircuitBreaker` — per-server CB (CLOSED → OPEN after N failures,
    HALF_OPEN probe after the recovery window). The clock is injectable so
    tests never sleep for real.
  * :class:`RetryPolicy`   — exponential backoff with **full jitter**;
    the RNG is injectable for deterministic assertions.
  * :class:`Bulkhead`      — per-server concurrency isolation (bounded
    semaphore) so a storm against one slow MCP server cannot exhaust the
    shared connection pool / file descriptors used by the others.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from enum import StrEnum
from types import TracebackType


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Async-friendly circuit breaker (state transitions are sync & cheap).

    Usage::

        if not breaker.allow_request():
            raise CircuitOpenError(...)          # reject before touching the network
        try:
            data = await call()
        except TransientFailure:
            breaker.record_failure()
            raise
        else:
            breaker.record_success()
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout_s: float = 30.0,
        time_func: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self._failure_threshold = failure_threshold
        self._recovery_timeout_s = recovery_timeout_s
        self._time_func = time_func
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> CircuitState:
        """Current state; lazily transitions OPEN → HALF_OPEN when the window elapses."""
        if (
            self._state is CircuitState.OPEN
            and self._opened_at is not None
            and self._time_func() - self._opened_at >= self._recovery_timeout_s
        ):
            self._state = CircuitState.HALF_OPEN
        return self._state

    @property
    def failure_count(self) -> int:
        return self._failure_count

    @property
    def failure_threshold(self) -> int:
        return self._failure_threshold

    @property
    def recovery_timeout_s(self) -> float:
        return self._recovery_timeout_s

    def allow_request(self) -> bool:
        """True when a request may proceed.

        In HALF_OPEN exactly one caller gets the probe; it must finish with
        ``record_success``, ``record_failure`` or ``release_probe``.
        """
        state = self.state
        if state is CircuitState.CLOSED:
            return True
        if state is CircuitState.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True
            return True
        return False

    def release_probe(self) -> None:
        """Give the half-open probe back without judging the server."""
        self._probe_in_flight = False

    def record_success(self) -> None:
        self._probe_in_flight = False
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._probe_in_flight = False
        self._failure_count += 1
        if self._state is CircuitState.HALF_OPEN or self._failure_count >= self._failure_threshold:
            self._trip()

    def _trip(self) -> None:
        self._state = CircuitState.OPEN
        self._opened_at = self._time_func()


class RetryPolicy:
    """Exponential backoff with full jitter: ``delay ~ U(0, min(cap, base * 2**(attempt-1)))``.

    Full jitter (AWS-style) decorrelates retries of concurrent callers and is
    the recommended default under partial server outages.
    """

    def __init__(
        self,
        max_attempts: int = 3,
        base_delay_s: float = 0.25,
        max_delay_s: float = 2.0,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self._rng = rng

    def delay_for(self, attempt: int) -> float:
        """Jittered delay before retrying after the given 1-based failed attempt."""
        cap = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
        return self._rng(0.0, cap)


class Bulkhead:
    """Per-server concurrency isolation via a bounded semaphore.

    ``is_full()`` is checked *before* the request leaves the gateway, so an
    exhausted server sheds load locally (no queued coroutines piling up on the
    shared httpx pool). Each MCP server gets its own instance — one slow
    server can hold at most ``max_concurrency`` slots.
    """

    def __init__(self, max_concurrency: int) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    def is_full(self) -> bool:
        """True when all permits are held (new requests should be shed)."""
        return self._semaphore.locked()

    async def __aenter__(self) -> Bulkhead:
        await self._semaphore.acquire()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._semaphore.release()
