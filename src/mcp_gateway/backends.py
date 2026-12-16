"""State/limit backends: кэш обменных токенов + rate limiter. Redis — опционален.

Главное правило: mcp-gateway стартует, проходит /ready и выполняет tools
без REDIS_URL. Redis — явный выбор backend'а (backend=redis), а не зависимость:

  * TokenCache:   none (NoopTokenCache) | memory (MemoryTTLCache) | redis;
  * RateLimiter:  off (DisabledRateLimiter) | local (LocalTokenBucketRateLimiter,
    per-pod) | redis (RedisRateLimiter — точный distributed limit);
  * Circuit breaker всегда local per-pod — см. resilience.py.

Нет silent fallback redis → memory/local: переключение backend'а меняет
семантику лимита/кэша (глобальный vs per-pod), поэтому это явный выбор в
конфигурации. Если backend=redis без MCP_REDIS_URL — fail fast на старте
(валидатор Settings + guard здесь, вторая линия обороны).

Redis-клиент — свой минимальный async RESP2-клиент (resp_client.py), а не
пакет ``redis``: gateway использует ровно GET/SET EX/DEL/INCR/EXPIRE/TTL/
PING/EVAL. Создание клиента — единственная точка отличия от redis-py;
протоколы TokenCache/RateLimiterBackend и формат ключей не изменились.
"""

import asyncio
import json
import logging
import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol

from .config import Settings
from .resp_client import RespClient

logger = logging.getLogger(__name__)

_TOKEN_CACHE_PREFIX = "mcp-gw:tx:"
_RATE_LIMIT_PREFIX = "mcp-gw:rl:"

# FIX(sharded-lock): число shard-локов MemoryTTLCache. Степень двойки —
# остаток от hash(key) % 2^k эквивалентен побитовому AND (дешевле %) и
# равномернее распределяет ключи; 16 покрывают contention до сотен
# конкурентных tool-вызовов на pod без памяти/сложности, ради которых
# нужен 32+.
_MEMORY_CACHE_LOCK_SHARDS = 16


# --- TokenCache -------------------------------------------------------------------


class TokenCache(Protocol):
    """Кэш обменных токенов: get/set/delete с TTL."""

    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...
    async def delete(self, key: str) -> None: ...


class NoopTokenCache:
    """backend=none: не кэшировать; каждый вызов идёт в token exchange.

    Допустимый режим (IdP выдерживает нагрузку), но число обменом может вырасти
    до числа активных реплик на пользователя/audience/scopes — следите за
    token_exchange_total и latency IdP (docs/state-backends.md).
    """

    async def get(self, key: str) -> str | None:
        return None

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        return None

    async def delete(self, key: str) -> None:
        return None


class MemoryTTLCache:
    """Bounded TTL/LRU кэш внутри процесса (backend=memory).

    * Ограничен по размеру (token_cache_max_entries), при переполнении
      вытесняется LRU-запись;
    * TTL по monotonic-часам; просроченная запись удаляется на чтении;
    * Sharded asyncio.Lock'и (см. _MEMORY_CACHE_LOCK_SHARDS) — безопасность
      при конкурентных tool-вызовах одного loop'а без глобального contention;
    * очищается при рестарте: это per-pod кэш, а не общее состояние.

    FIX(4.2): запись — тройка ``(key_hash, value, expires_at)``. Хэш ключа
    вычисляется один раз на операцию (при записи — и сохраняется в запись):
    выбор shard'а использует тот же предвычисленный хэш, поэтому каждый
    get/set/delete вызывает ``hash(key)`` ровно один раз вместо повторного
    пересчёта внутри ``_lock_for``. Для str CPython кэширует собственный хэш,
    но это убирает дублирующие вычисления на горячем пути и делает запись
    самодокументируемой (хэш источника === хэш ключа — инвариант, который
    проверяют тесты).
    """

    def __init__(self, max_entries: int = 5000) -> None:
        self._max_entries = max(1, max_entries)
        # FIX(4.2): (key_hash, value, expires_at) — см. докстринг класса.
        self._data: OrderedDict[str, tuple[int, str, float]] = OrderedDict()
        # FIX(sharded-lock): один глобальный asyncio.Lock сериализовал ВСЕ
        # операции кэша (get/set/delete по всем ключам) — точка contention на
        # каждом tool-вызове при высокой конкурентности. Ширдим по хэшу ключа:
        # операции с разными ключами не блокируют друг друга. Loop-safety:
        # критические секции не содержат await кроме самого захвата лока, а
        # мутации OrderedDict/loop'у не уступают — cross-key eviction (LRU
        # popitem под чужим shard) остаётся структурно безопасным; гонка
        # возможна только между корутинами на разных ключах и тривиальна по
        # семантике (вытеснение LRU best-effort). hash(str) стабилен внутри
        # процесса (randomization per-process, не per-call) — shard одного
        # ключа детерминирован на всём жизненном цикле кэша.
        self._locks: tuple[asyncio.Lock, ...] = tuple(
            asyncio.Lock() for _ in range(_MEMORY_CACHE_LOCK_SHARDS)
        )

    def _shard_index(self, key_hash: int) -> int:
        """Номер shard'а для предвычисленного хэша (детерминирован в процессе)."""
        return key_hash % len(self._locks)

    def _lock_for(self, key: str) -> asyncio.Lock:
        """Shard-лок по хэшу ключа (оставлен для внешних вызывающих/тестов)."""
        return self._locks[self._shard_index(hash(key))]

    async def get(self, key: str) -> str | None:
        key_hash = hash(key)  # FIX(4.2): единственное вычисление на доступ
        async with self._locks[self._shard_index(key_hash)]:
            entry = self._data.get(key)
            if entry is None:
                return None
            _stored_hash, value, expires_at = entry
            if time.monotonic() >= expires_at:
                del self._data[key]
                return None
            self._data.move_to_end(key)  # LRU touch
            return value

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        ttl = max(1.0, float(ttl_seconds))
        key_hash = hash(key)  # FIX(4.2): одно вычисление — и на shard, и в запись
        async with self._locks[self._shard_index(key_hash)]:
            self._data.pop(key, None)
            self._data[key] = (key_hash, value, time.monotonic() + ttl)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)  # самая старая / LRU

    async def delete(self, key: str) -> None:
        key_hash = hash(key)  # FIX(4.2): единственное вычисление на доступ
        async with self._locks[self._shard_index(key_hash)]:
            self._data.pop(key, None)

    def __len__(self) -> int:
        return len(self._data)


class RedisTokenCache:
    """Общий кэш между репликами (backend=redis). Требует MCP_REDIS_URL.

    Клиент — свой RespClient (resp_client.py); параметр ``client=`` сохранён
    для инъекции заглушек в тестах.
    """

    def __init__(self, redis_url: str | None = None, *, client: Any | None = None) -> None:
        if client is not None:
            self._client = client  # инъекция для тестов
        else:
            _require_redis_url(redis_url, "TOKEN_CACHE_BACKEND=redis")
            if redis_url is None:  # гарантия _require_redis_url (fail fast)
                raise RuntimeError("redis_url обязателен")
            self._client = RespClient.from_url(redis_url)

    @property
    def redis_client(self) -> Any:
        """Внутренний RespClient — для readiness-пробы /ready.

        FIX(3.3): health-router пингует уже открытое соединение бэкенда
        (одно на процесс) вместо нового RespClient на каждый вызов /ready.
        Тип Any — как у ``_client`` (возможна инъекция заглушек в тестах).
        """
        return self._client

    async def get(self, key: str) -> str | None:
        raw = await self._client.get(_TOKEN_CACHE_PREFIX + key)
        if isinstance(raw, bytes):
            raw = raw.decode()
        if not isinstance(raw, str):
            return None
        # FIX(audit2-1): запись привязана к своему ключу (envelope {"k","v"}).
        # Если значение пришло от другого ключа (рассинхронизация соединения,
        # коллизия, подмена в Redis) — считаем промахом, а не отдаём чужой токен.
        try:
            envelope = json.loads(raw)
        except ValueError:
            return None
        if (
            isinstance(envelope, dict)
            and envelope.get("k") == key
            and isinstance(envelope.get("v"), str)
        ):
            return str(envelope["v"])
        logger.warning("Redis token cache: запись не соответствует ключу — игнорируем")
        return None

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        envelope = json.dumps({"k": key, "v": value}, separators=(",", ":"))
        await self._client.set(_TOKEN_CACHE_PREFIX + key, envelope, ex=max(1, int(ttl_seconds)))

    async def delete(self, key: str) -> None:
        await self._client.delete(_TOKEN_CACHE_PREFIX + key)

    async def ping(self) -> None:
        """Readiness-проба: Redis обязателен только при backend=redis."""
        pong = await self._client.ping()
        if not pong:
            raise ConnectionError("Redis PING вернул falsy")

    async def aclose(self) -> None:
        await self._client.aclose()


# --- RateLimiter ---------------------------------------------------------------------


@dataclass(frozen=True)
class RateLimitDecision:
    """Результат одной проверки allow()."""

    allowed: bool
    remaining: int
    retry_after: float  # секунд до пополнения окна (0 если разрешено)


class RateLimiterBackend(Protocol):
    async def allow(self, key: str, limit: int, window_seconds: float) -> RateLimitDecision: ...


class DisabledRateLimiter:
    """backend=off: gateway не лимитит; полагаемся на IdP/ingress/downstream."""

    async def allow(self, key: str, limit: int, window_seconds: float) -> RateLimitDecision:
        return RateLimitDecision(allowed=True, remaining=limit, retry_after=0.0)


class LocalTokenBucketRateLimiter:
    """Per-pod token bucket (backend=local).

    * Ключ = sub/client_id (+ namespace сервиса); capacity = limit,
      пополнение = limit / window_seconds токенов в секунду;
    * Защищает процесс от залётного вызывающего — НЕ точный глобальный
      security boundary: effective global limit ≈ local_limit × replicas
      (docs/state-backends.md);
    * Ограниченное число ключей с вытеснением наименее активных.
    """

    def __init__(self, max_keys: int = 10_000) -> None:
        # FIX: dict → OrderedDict — порядок вставки = LRU-порядок активности;
        # это даёт O(1)-вытеснение вместо O(N) min(...) на каждый вызов allow()
        # при 10k+ ключей (та же схема, что в MemoryTTLCache).
        self._buckets: OrderedDict[str, list[float]] = OrderedDict()
        self._max_keys = max(1, max_keys)
        self._lock = asyncio.Lock()

    async def allow(self, key: str, limit: int, window_seconds: float) -> RateLimitDecision:
        capacity = max(1.0, float(limit))
        # FIX: clamp max(1.0, window) ломал суб-секундные окна (refill-тесты:
        # window=0.05 → 20 токенов/с, а не 1). Защищаемся только от окна <= 0.
        window = float(window_seconds) if window_seconds > 0 else 1.0
        refill_per_sec = capacity / window
        now = time.monotonic()
        async with self._lock:
            tokens, last_refill = self._buckets.get(key, (capacity, now))
            tokens = min(capacity, tokens + max(0.0, now - last_refill) * refill_per_sec)
            allowed = tokens >= 1.0
            if allowed:
                tokens -= 1.0
            # FIX: move_to_end при обновлении существующего ключа — активный
            # клиент становится «свежим» в LRU-порядке (перезапись значения
            # в OrderedDict позицию не меняет).
            if key in self._buckets:
                self._buckets.move_to_end(key)
            self._buckets[key] = [tokens, now]
            self._evict_if_needed()
        retry_after = 0.0 if allowed else (1.0 - tokens) / refill_per_sec
        return RateLimitDecision(
            allowed=allowed, remaining=max(0, int(tokens)), retry_after=retry_after
        )

    def _evict_if_needed(self) -> None:
        # FIX: O(1) popitem(last=False) вместо O(N) min(...) — вытесняется
        # наименее recently active ключ (LRU), сложность allow() → O(1).
        while len(self._buckets) > self._max_keys:
            self._buckets.popitem(last=False)


# FIX(N5): атомарный fixed-window счётчик одним Lua-скриптом. INCR и условный
# EXPIRE исполняются на стороне Redis единым EVAL: между командами нет точки
# обрыва соединения, поэтому ключ не может остаться «вечным» без TTL даже при
# падении клиента/сервера посреди операции (последовательные INCR→EXPIRE или
# SET NX + INCR оставляли окно гонки / лишний round-trip). EXPIRE ставится
# только при первом INCR (count == 1) — TTL окна не сдвигается активными
# запросами, счётчик умирает через ttl_seconds после создания.
_RATE_LIMIT_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


class RedisRateLimiter:
    """Fixed-window limiter в Redis (backend=redis): точный distributed limit.

    Ключ содержит номер окна ``floor(now / window_seconds)``; счётчик сбрасывается
    сам по TTL. INCR+EXPIRE атомарны — один EVAL на вызов (см. _RATE_LIMIT_LUA).
    Дробные окна поддерживаются: TTL считается через math.ceil (EXPIRE принимает
    целые секунды), см. allow(). Одно соединение на процесс (общее для
    per-service лимитеров). Клиент — свой RespClient; ``client=`` сохранён для
    инъекции в тестах.
    """

    def __init__(self, redis_url: str | None = None, *, client: Any | None = None) -> None:
        if client is not None:
            self._client = client  # инъекция для тестов
        else:
            _require_redis_url(redis_url, "RATE_LIMIT_BACKEND=redis")
            if redis_url is None:  # гарантия _require_redis_url (fail fast)
                raise RuntimeError("redis_url обязателен")
            self._client = RespClient.from_url(redis_url)

    @property
    def redis_client(self) -> Any:
        """Внутренний RespClient — для readiness-пробы /ready.

        FIX(3.3): health-router пингует уже открытое соединение бэкенда
        (одно на процесс, общее для per-service лимитеров) вместо нового
        RespClient на каждый вызов /ready.
        """
        return self._client

    async def allow(self, key: str, limit: int, window_seconds: float) -> RateLimitDecision:
        # FIX(fractional-windows): clamp max(1.0, ...) молча удваивал окно для
        # суб-секундных конфигураций (window=0.5 → фактически 1s, т.е. ×2 к
        # разрешённому рейту). Защищаемся только от окна <= 0 — та же схема,
        # что в LocalTokenBucketRateLimiter.allow().
        window = float(window_seconds) if window_seconds > 0 else 1.0
        # FIX(fractional-windows): явный math.floor для номера окна. Для дробных
        # окон ``int(time.time() // window)`` полагался на тонкости float-деления
        # (промо-семантика // смешанного типа); floor(t / window) делает
        # семантику «номер окна = целая часть t/window» явной и предсказуемой.
        window_id = math.floor(time.time() / window)
        rl_key = f"{_RATE_LIMIT_PREFIX}{key}:{window_id}"
        # FIX(fractional-windows): TTL = ceil(window) + 1 вместо int(window) + 1.
        # EXPIRE принимает только целые секунды: при дробном окне усечение вниз
        # могло дать TTL, КОРоче длительности окна (ключ умирал посреди своего
        # окна → счётчик сбрасывался раньше времени и два «живых» состояния
        # одного окна перекрывались). ceil гарантирует TTL >= window при любом
        # дробном значении; +1 — запас на задержки сети/дрейф между репликами.
        ttl_seconds = math.ceil(window) + 1
        # FIX(N5): один атомарный round-trip EVAL вместо SET NX + INCR: скрипт
        # создаёт ключ и ставит EXPIRE единым сообщением, поэтому TTL
        # гарантирован с момента создания — обрыв соединения между командами
        # больше не оставляет «вечный» счётчик окна в Redis.
        count = int(await self._client.eval(_RATE_LIMIT_LUA, 1, rl_key, ttl_seconds))
        # FIX(N5): раунд-трип TTL убран — retry_after считаем локально от границы
        # окна (сколько секунд осталось до конца текущего fixed-window).
        retry_after = window - (time.time() % window)
        allowed = count <= limit
        return RateLimitDecision(
            allowed=allowed,
            remaining=max(0, limit - count),
            retry_after=retry_after if not allowed else 0.0,
        )

    async def aclose(self) -> None:
        """Закрыть соединение клиента (cleanup-стек create_app)."""
        await self._client.aclose()


# --- Фабрики ---------------------------------------------------------------------------


def _require_redis_url(redis_url: str | None, what: str) -> None:
    """Fail-fast guard (вторая линия обороны после валидатора Settings)."""
    if not redis_url:
        raise ValueError(
            f"Backend {what} требует MCP_REDIS_URL. Задайте REDIS_URL или "
            "переключите backend на memory/local/off — silent fallback не "
            "делается (меняется семантика лимита/кэша)."
        )


def redis_required_by_backends(settings: Settings) -> bool:
    """Redis обязателен для readiness только если какой-то backend=redis."""
    return settings.token_cache_backend == "redis" or settings.rate_limit_backend == "redis"


def build_token_cache(settings: Settings) -> TokenCache:
    """Кэш токенов по конфигу: none | memory | redis. Без silent fallback."""
    backend = settings.token_cache_backend
    if backend == "none":
        return NoopTokenCache()
    if backend == "memory":
        return MemoryTTLCache(max_entries=settings.token_cache_max_entries)
    _require_redis_url(settings.redis_url, "TOKEN_CACHE_BACKEND=redis")
    return RedisTokenCache(settings.redis_url)


def build_rate_limiter_backend(settings: Settings) -> RateLimiterBackend:
    """Rate limiter по конфигу: off | local | redis. Без silent fallback."""
    backend = settings.rate_limit_backend
    if backend == "off":
        return DisabledRateLimiter()
    if backend == "local":
        return LocalTokenBucketRateLimiter()
    _require_redis_url(settings.redis_url, "RATE_LIMIT_BACKEND=redis")
    return RedisRateLimiter(settings.redis_url)


def describe_backends(settings: Settings) -> str:
    """Одна строка для лога старта (наблюдаемость выбора backend'ов)."""
    return (
        f"token_cache={settings.token_cache_backend} "
        f"rate_limit={settings.rate_limit_backend} "
        f"circuit_breaker={settings.circuit_breaker_backend} "
        f"redis={'set' if settings.redis_url else 'unset'}"
    )


def warn_if_redis_insecure(settings: Settings) -> None:
    """FIX(N14): warning при старте, если backend=redis и URL без TLS.

    Обменные токены лежат в Redis plaintext, поэтому требуются ACL/TLS
    (``rediss://``) и сетевая изоляция — см. docs/state-backends.md. Это
    предупреждение, а не fail fast: TLS может терминироваться вне URL
    (sidecar/stunnel), решение остаётся за оператором.
    """
    if not redis_required_by_backends(settings):
        return
    url = settings.redis_url or ""
    if url and not url.lower().startswith("rediss://"):
        logger.warning(
            "Redis backend включён, но MCP_REDIS_URL без TLS (не rediss://): "
            "обменные токены хранятся plaintext. Используйте rediss:// + ACL "
            "и сетевую изоляцию (docs/state-backends.md)."
        )
