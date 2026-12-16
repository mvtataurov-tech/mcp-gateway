"""Тесты второй волны аудита (точечные фиксы, без новых зависимостей).

  * 1.1 RespClient.eval: публичный метод проксирует аргументы в _execute("EVAL", ...),
      а encode_command сериализует int-аргументы (numkeys) как $-bulk string;
  * 1.2 async-загрузка спеки: load_spec/load_policy_spec — корутины на
      httpx.AsyncClient; сетевое ожидание уступает управление event loop'у
      (синхронный httpx.get блокировал бы весь gateway);
  * 1.3 CircuitBreaker: отмена probe, доставленная на `await self._lock` внутри
      except-обработчика call() (зазор между try и сбросом _probe_in_flight),
      не залипает флагом навсегда — следующий вызов снова становится probe'ом,
      а не получает CircuitOpenError вечно.

asyncio_mode=auto (pyproject.toml) — декораторы не нужны.
"""

import asyncio
import inspect
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from mcp_gateway import server as gateway_server
from mcp_gateway import services_server, spec_loader
from mcp_gateway.config import Settings
from mcp_gateway.resilience import CircuitBreaker
from mcp_gateway.resp_client import RespClient, encode_command
from mcp_gateway.service_policy import ServicePolicy

SPEC_BODY = b'{"openapi": "3.0.3", "info": {"title": "t", "version": "1"}, "paths": {}}'


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, auth_enabled=False, **overrides)  # type: ignore[call-arg]


# --- 1.1 RespClient.eval ---------------------------------------------------------


async def test_eval_forwards_arguments_to_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    """eval(script, numkeys, *args) → _execute("EVAL", script, numkeys, *args)."""
    client = RespClient.from_url("redis://localhost:6379/0")
    execute = AsyncMock(return_value=1)
    monkeypatch.setattr(client, "_execute", execute)

    result = await client.eval("return redis.call('INCR', KEYS[1])", 1, "rl:key:42", 61)

    assert result == 1
    execute.assert_awaited_once_with(
        "EVAL", "return redis.call('INCR', KEYS[1])", 1, "rl:key:42", 61
    )


def test_encode_command_serializes_int_numkeys_as_bulk_string() -> None:
    """numkeys (int) кодируется как $-bulk string — EVAL корректно фреймится в RESP."""
    encoded = encode_command("EVAL", "return 1", 1, "key")
    assert encoded == b"*4\r\n$4\r\nEVAL\r\n$8\r\nreturn 1\r\n$1\r\n1\r\n$3\r\nkey\r\n"


# --- 1.2 async-загрузка спеки -----------------------------------------------------


class _GatedAsyncClient:
    """Заглушка httpx.AsyncClient: get() ждёт открытия шлюза из теста.

    Ожидание — через asyncio.Event (await внутри loop'а, не блокирующий sleep):
    если бы загрузчик делал синхронный httpx.get, event loop заблокировался бы,
    и конкурентная задача теста не успела бы исполниться до открытия шлюза.
    """

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self._started = started
        self._release = release

    async def __aenter__(self) -> "_GatedAsyncClient":  # noqa: PYI034
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, url: str) -> httpx.Response:
        self._started.set()
        await self._release.wait()
        # FIX: request обязателен — загрузчик спеки вызывает raise_for_status(),
        # а без привязанного Request httpx бросает RuntimeError ("Cannot call
        # raise_for_status as the request instance has not been set").
        return httpx.Response(200, content=SPEC_BODY, request=httpx.Request("GET", url))


async def test_load_spec_url_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Загрузка спеки по URL приостанавливается на await — loop остаётся живым."""
    started = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        spec_loader.httpx,  # type: ignore[attr-defined]
        "AsyncClient",
        lambda **kwargs: _GatedAsyncClient(started, release),
    )
    settings = _settings(openapi_spec_url="http://spec.test/openapi.json")

    loader = asyncio.create_task(spec_loader.load_spec(settings))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Пока загрузка ждёт «сеть», loop свободен: конкурентная задача исполняется.
    ran = {"value": False}

    async def tick() -> None:
        ran["value"] = True

    await asyncio.wait_for(tick(), timeout=2.0)
    assert ran["value"] is True

    release.set()
    spec = await asyncio.wait_for(loader, timeout=2.0)
    assert spec["openapi"] == "3.0.3"


async def test_load_policy_spec_url_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_policy_spec по spec_url — та же async-схема (не блокирует loop)."""
    started = asyncio.Event()
    release = asyncio.Event()
    monkeypatch.setattr(
        services_server.httpx,  # type: ignore[attr-defined]
        "AsyncClient",
        lambda **kwargs: _GatedAsyncClient(started, release),
    )
    policy = ServicePolicy(
        name="orders",
        base_url="http://orders.test",
        audience="orders-api",
        spec_url="http://spec.test/openapi.json",
    )

    loader = asyncio.create_task(services_server.load_policy_spec(policy))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    ran = {"value": False}

    async def tick() -> None:
        ran["value"] = True

    await asyncio.wait_for(tick(), timeout=2.0)
    assert ran["value"] is True

    release.set()
    spec = await asyncio.wait_for(loader, timeout=2.0)
    assert spec is not None and spec["openapi"] == "3.0.3"


def test_gateway_async_entry_points_are_coroutines() -> None:
    """Точечный контракт волны 2: загрузка спеки и сборка сервера — корутины."""
    assert inspect.iscoroutinefunction(spec_loader.load_spec)
    assert inspect.iscoroutinefunction(services_server.load_policy_spec)
    assert inspect.iscoroutinefunction(services_server.mount_services)
    assert inspect.iscoroutinefunction(gateway_server.create_server)


# --- 1.3 CircuitBreaker: отмена probe в зазоре захвата лока ------------------------


async def test_probe_cancelled_during_lock_wait_releases_flag() -> None:
    """Регрессия: cancel, доставленный на `await self._lock` except-обработчика.

    Отмена probe во время самого fn() обрабатывалась (except BaseException), но
    отмена, попавшая в `await self._lock` ВНУТРИ обработчика (зазор между try и
    сбросом _probe_in_flight), прерывала сам обработчик — флаг залипал навсегда:
    breaker в half_open вечно отдавал CircuitOpenError без попыток восстановления.
    Зазор воспроизводится детерминированно: lock удерживается тестом, отмена бьёт
    в блокирующий захват обработчика; finally + shield гарантируют сброс флага.
    """
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"
    await asyncio.sleep(0.06)  # recovery_timeout истёк → следующий вызов станет probe'ом

    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def slow_fail() -> str:
        entered.set()
        await proceed.wait()
        raise httpx.ConnectError("boom")

    task = asyncio.create_task(breaker.call(slow_fail))
    await asyncio.wait_for(entered.wait(), timeout=2.0)  # probe in flight (fn вызван)

    # Lock свободен (probe отпустил его до входа в fn) — захватываем его тестом:
    # после отказа fn() except-обработчик заблокируется на `async with self._lock`.
    await breaker._lock.acquire()
    proceed.set()
    await asyncio.sleep(0.01)  # обработчик дошёл до блокирующего захвата лока

    task.cancel()  # CancelledError доставляется ровно в этот await (зазор try/finally)
    breaker._lock.release()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Флаг не залип: breaker остаётся half_open, следующий вызов — снова probe.
    assert breaker.state == "half_open"

    async def ok() -> str:
        return "ok"

    assert await asyncio.wait_for(breaker.call(ok), timeout=2.0) == "ok"
    assert breaker.state == "closed"
