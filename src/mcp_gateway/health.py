"""Health check эндпоинты.

- ``GET /health`` — liveness процесса: отдаёт 200 всегда; Redis НЕ проверяет
  никогда (иначе рестарт Redis ронял бы pod'ы по liveness).
- ``GET /ready``  — readiness: только обязательные зависимости текущего режима:
    * OpenAPI-спека загружена (или смонтированы сервисы);
    * JWKS/IdP — если передан jwks_probe;
    * Redis — ТОЛЬКО если какой-то backend=redis (TOKEN_CACHE_BACKEND или
      RATE_LIMIT_BACKEND). В Redis-free baseline (memory/local/off) Redis
      не проверяется и не требуется.

Downstream-сервисы живым вызовом НЕ пингуются: их состояние видно через
gauge circuit_breaker в /metrics — иначе readiness-пробы роняли бы боевой API.
Результаты проверок кэшируются на ``checks_cache_ttl`` секунд.

Redis-проба идёт через свой RESP-клиент (resp_client.py): отдельное соединение
на проверку, ping, aclose() в finally — пакет ``redis`` не нужен.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter

from .backends import redis_required_by_backends
from .config import get_settings
from .resp_client import RespClient

logger = logging.getLogger(__name__)


class _CheckCache:
    """Кэш результата проверок: повторный прогон не чаще раза в TTL."""

    def __init__(self, ttl_seconds: float) -> None:
        self._ttl = max(0.0, ttl_seconds)
        self._checked_at: float | None = None
        self._result: dict[str, Any] | None = None

    def fresh(self) -> bool:
        return (
            self._result is not None
            and self._checked_at is not None
            and (time.monotonic() - self._checked_at) < self._ttl
        )

    def store(self, result: dict[str, Any]) -> None:
        self._result = result
        self._checked_at = time.monotonic()

    @property
    def result(self) -> dict[str, Any] | None:
        return self._result


def get_health_router(
    spec_ready: Callable[[], bool] | None = None,
    *,
    jwks_probe: Callable[[], Awaitable[None]] | None = None,
    checks_cache_ttl: float = 10.0,
) -> APIRouter:
    """Роутер /health + /ready без глобального состояния.

    Проверку спеки передают колбэком из ``create_app()``; JWKS-пробу —
    фабрикой там же (только если MCP_OIDC_JWKS_URL настроен).
    """
    router = APIRouter()
    cache = _CheckCache(checks_cache_ttl)

    async def _check_redis() -> None:
        settings = get_settings()
        if not redis_required_by_backends(settings):
            # Redis-free baseline: memory/local/off — проверять нечего.
            return
        if not settings.redis_url:
            # Guard: в нормальном потоке сюда не попадаем (fail fast на старте),
            # но /ready не должен падать из-за кривого мока настроек.
            return
        # Свой RESP-клиент: отдельное соединение на пробу, закрываем в finally.
        client = RespClient.from_url(settings.redis_url)
        try:
            await client.ping()
        finally:
            await client.aclose()

    async def _run_checks() -> dict[str, Any]:
        if spec_ready is not None and not spec_ready():
            return {"status": "not_ready", "error": "OpenAPI-спека не загружена"}
        checks: list[tuple[str, Callable[[], Awaitable[None]]]] = [("redis", _check_redis)]
        if jwks_probe is not None:
            checks.append(("jwks", jwks_probe))
        for name, check in checks:
            try:
                await check()
            except Exception as exc:  # noqa: BLE001 — любая ошибка = not ready
                logger.error("Readiness check '%s' failed: %s", name, exc)
                return {"status": "not_ready", "error": f"{name}: {exc}"}
        return {"status": "ready"}

    @router.get("/health")
    async def health_check() -> dict[str, str]:
        """Liveness probe: процесс жив. Redis никогда не проверяется."""
        return {"status": "ok"}

    @router.get("/ready")
    async def readiness_check() -> dict[str, Any]:
        if cache.fresh():
            cached = cache.result
            assert cached is not None  # noqa: S101 — fresh ⇒ result задан
            return cached
        result = await _run_checks()
        cache.store(result)
        return result

    return router