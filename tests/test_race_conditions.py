"""Race-condition тесты (acceptance criteria: pytest-asyncio + asyncio.gather).

Покрывают конкурентные фиксы, где корутины реально интерлифвятся:

  * Thundering herd CircuitBreaker (resilience.py): переход open → half_open
    и захват probe атомарны под asyncio.Lock; ровно один запрос проходит как
    probe, остальные получают CircuitOpenError, пока probe не ответит.
    Отдельно — cancelled-probe: отмена не «залипает» флагом навсегда;
  * Sharded locks MemoryTTLCache (backends.py): конкурентные get/set/delete
    по сотням ключей — без дедлоков/порчи, bound сохраняется; contention на
    одном ключе не ломает инварианты OrderedDict;
  * Атомарный EVAL RedisRateLimiter (backends.py + resp_client.py): N
    конкурентных allow() в одно окно — счётчик точен (ровно ``limit`` allowed,
    lost updates нет), TTL ставится один раз при создании ключа.

asyncio_mode=auto (pyproject.toml) — декораторы не нужны; gather с
return_exceptions=True позволяет ассертить точный состав результатов.
"""

import asyncio
from typing import Any

import httpx
import pytest

from mcp_gateway.backends import MemoryTTLCache, RedisRateLimiter
from mcp_gateway.resilience import CircuitBreaker, CircuitOpenError

# --- Circuit breaker: thundering herd в half_open --------------------------------


async def _open_breaker(breaker: CircuitBreaker) -> None:
    """Открывает breaker одной ошибкой и ждёт истечения recovery_timeout."""

    async def failing() -> str:
        raise httpx.ConnectError("boom")

    with pytest.raises(httpx.ConnectError):
        await breaker.call(failing)
    assert breaker.state == "open"
    await asyncio.sleep(0.06)  # recovery_timeout=0.05 истёк → следующий станет probe


async def test_half_open_single_probe_success_closes() -> None:
    """20 конкурентных вызовов после open: ровно один probe доходит до fn.

    Остальные 19 получают CircuitOpenError, пока probe исполняется (fn спит —
    детерминированное окно интерливинга); успешный probe закрывает breaker.
    """
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")
    await _open_breaker(breaker)

    calls: dict[str, int] = {"n": 0}

    async def slow_ok() -> str:
        calls["n"] += 1
        await asyncio.sleep(0.05)  # probe in flight — остальные не должны пройти
        return "ok"

    results: list[Any] = await asyncio.gather(
        *(breaker.call(slow_ok) for _ in range(20)), return_exceptions=True
    )
    oks = [r for r in results if r == "ok"]
    opens = [r for r in results if isinstance(r, CircuitOpenError)]
    assert len(oks) == 1  # ровно один probe прошёл
    assert len(opens) == 19  # остальные — CircuitOpenError до ответа probe'а
    assert calls["n"] == 1  # fn вызван один раз (лавина проб не запустилась)
    assert breaker.state == "closed"  # успешный probe закрыл breaker


async def test_half_open_single_probe_failure_reopens() -> None:
    """Неудачный probe не устраивает лавину: один вызов fn, breaker снова open."""
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")
    await _open_breaker(breaker)

    calls: dict[str, int] = {"n": 0}

    async def slow_fail() -> str:
        calls["n"] += 1
        await asyncio.sleep(0.05)
        raise httpx.ConnectError("still down")

    results: list[Any] = await asyncio.gather(
        *(breaker.call(slow_fail) for _ in range(20)), return_exceptions=True
    )
    connect_errors = [r for r in results if isinstance(r, httpx.ConnectError)]
    opens = [r for r in results if isinstance(r, CircuitOpenError)]
    assert len(connect_errors) == 1  # отказ — собственный probe
    assert len(opens) == 19
    assert calls["n"] == 1  # параллельных проб на упавший downstream нет
    assert breaker.state == "open"  # half_open → open снова (отказ засчитан)


async def test_cancelled_probe_does_not_stick() -> None:
    """Отмена probe (shutdown/timeout) — не отказ: флаг снят, следующий станет probe.

    CancelledError — BaseException: не считается ошибкой downstream, но и
    _probe_in_flight не должен зависеть навсегда (иначе breaker в half_open
    вечно отдавал бы CircuitOpenError без единой попытки восстановления).
    """
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=0.05, name="svc")
    await _open_breaker(breaker)

    started = asyncio.Event()

    async def hanging() -> str:
        started.set()
        await asyncio.sleep(30)  # сам не завершится
        return "never"

    task = asyncio.create_task(breaker.call(hanging))
    await started.wait()

    # Пока probe in flight — параллельный вызов получает CircuitOpenError.
    with pytest.raises(CircuitOpenError):
        await breaker.call(hanging)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Флаг снят: следующий вызов снова становится probe'ом (не зависает навсегда).
    async def ok() -> str:
        return "ok"

    assert await breaker.call(ok) == "ok"
    assert breaker.state == "closed"


# --- MemoryTTLCache: sharded locks ------------------------------------------------


async def test_sharded_locks_concurrent_mixed_ops() -> None:
    """200 ключей × конкурентные set/get/delete: без дедлоков, bound сохраняется.

    Разные ключи попадают в разные shard-локи (hash % 16) — глобального
    сериализатора больше нет; инварианты (bounded size, живость после шторма)
    должны держаться при произвольном интерливинге корутин.
    """
    cache = MemoryTTLCache(max_entries=64)

    async def writer(i: int) -> None:
        await cache.set(f"k{i}", f"v{i}", ttl_seconds=60)

    async def reader(i: int) -> None:
        await cache.get(f"k{i % 200}")

    async def deleter(i: int) -> None:
        await cache.delete(f"k{i}")

    # gather без return_exceptions: любое исключение (deadlock-проверка по
    # таймауту loop'а, порча OrderedDict) всплывает и роняет тест.
    await asyncio.gather(
        *(writer(i) for i in range(200)),
        *(reader(i) for i in range(100)),
        *(deleter(i) for i in range(50)),
    )

    assert len(cache) <= 64  # bound LRU не превышен
    await cache.set("probe", "v", ttl_seconds=60)
    assert await cache.get("probe") == "v"  # кэш жив после конкурентного шторма


async def test_sharded_locks_same_key_contention() -> None:
    """50 конкурентных записей в один ключ: last-write-wins, без порчи состояния."""
    cache = MemoryTTLCache(max_entries=10)

    async def writer(i: int) -> None:
        await cache.set("hot", f"v{i}", ttl_seconds=60)

    await asyncio.gather(*(writer(i) for i in range(50)))

    value = await cache.get("hot")
    assert value is not None and value.startswith("v")  # одно из записанных значений
    assert len(cache) == 1  # ключ один, дублей от конкурентных set нет


# --- RedisRateLimiter: атомарный EVAL под конкурентностью --------------------------


class _YieldingEvalFake:
    """Заглушка RespClient.eval с yield — как реальный сетевой round-trip.

    ``await asyncio.sleep(0)`` перед инкрементом форсирует интерливинг
    корутин-клиентов: атомарность garantируется тем, что сам скрипт на стороне
    Redis исполняется единым сообщением (INCR + условный EXPIRE), а не клиентом.
    """

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: object) -> int:
        assert numkeys == 1
        await asyncio.sleep(0)
        key = str(args[0])
        ttl = int(args[1])  # type: ignore[call-overload]
        count = self.counters.get(key, 0) + 1
        self.counters[key] = count
        if count == 1:
            self.ttls[key] = ttl  # EXPIRE только при первом INCR (count == 1)
        return count


async def test_redis_limiter_concurrent_no_lost_updates() -> None:
    """30 конкурентных allow() против limit=10: ровно 10 allowed, TTL один раз.

    Все корутины бьют в один ключ одного окна; счётчик (атомарный на стороне
    Redis) не теряет инкременты — allowed ровно до лимита, остальные отклонены;
    TTL окна выставлен при создании ключа (ceil(60)+1 = 61).
    """
    fake = _YieldingEvalFake()
    limiter = RedisRateLimiter(client=fake)

    results: list[Any] = await asyncio.gather(
        *(limiter.allow("agent-1", limit=10, window_seconds=60.0) for _ in range(30))
    )

    allowed = sum(1 for r in results if r.allowed)
    assert allowed == 10  # no lost updates: счётчик точен
    key = next(iter(fake.counters))
    assert fake.ttls[key] == 61  # TTL = ceil(window) + 1, при создании ключа
