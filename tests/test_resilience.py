"""CircuitBreaker и retry_async."""

import asyncio

import httpx
import pytest

from mcp_gateway.resilience import CircuitBreaker, CircuitOpenError, retry_async


async def test_breaker_opens_after_threshold() -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=30.0, name="orders")
    calls = {"n": 0}

    async def failing() -> str:
        calls["n"] += 1
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "closed"

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"

    # Открытый breaker не дёргает fn вообще.
    before = calls["n"]
    with pytest.raises(CircuitOpenError) as exc_info:
        await breaker.call(failing)
    assert calls["n"] == before
    assert exc_info.value.retry_after > 0


async def test_breaker_half_open_recovers() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"

    await asyncio.sleep(0.06)

    async def ok() -> str:
        return "fine"

    result = await breaker.call(ok)
    assert result == "fine"
    assert breaker.state == "closed"


async def test_breaker_half_open_failure_reopens() -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    await asyncio.sleep(0.06)
    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"


async def test_retry_succeeds_on_last_attempt() -> None:
    attempts = {"n": 0}

    async def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("transient")
        return "ok"

    result = await retry_async(flaky, attempts=2, base_delay=0.0)
    assert result == "ok"
    assert attempts["n"] == 3


async def test_retry_exhausts_and_reraises() -> None:
    async def always_fails() -> str:
        raise httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        await retry_async(always_fails, attempts=2, base_delay=0.0)


async def test_retry_skips_non_transport_errors() -> None:
    calls = {"n": 0}

    async def app_error() -> str:
        calls["n"] += 1
        raise ValueError("не транспортная")

    with pytest.raises(ValueError):
        await retry_async(app_error, attempts=3, base_delay=0.0)
    assert calls["n"] == 1  # без повторов
