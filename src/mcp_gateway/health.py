"""Health check эндпоинты.

- ``GET /health`` — liveness: процесс жив, отдаёт 200 всегда.
- ``GET /ready``  — readiness: пингует Redis, если он настроен.

Фабрика ``get_health_router()`` возвращает роутер, привязанный к настройкам,
— никакой глобальной зависимости на уровне модуля.
"""

import logging

from fastapi import APIRouter

from .config import get_settings

logger = logging.getLogger(__name__)


def get_health_router() -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health_check() -> dict[str, str]:
        """Liveness probe: процесс жив."""
        return {"status": "ok"}

    @router.get("/ready")
    async def readiness_check() -> dict[str, str]:
        """Readiness probe: проверяем внешние зависимости (Redis)."""
        settings = get_settings()
        if settings.redis_url:
            try:
                # Ленивый импорт: redis нужен только если настроен redis_url.
                import redis.asyncio as redis

                client = redis.from_url(settings.redis_url)
                await client.ping()
                await client.aclose()
                return {"status": "ready"}
            except Exception as e:  # noqa: BLE001 — любая ошибка = not ready
                logger.error("Redis readiness check failed: %s", e)
                return {"status": "not_ready", "error": str(e)}

        return {"status": "ready"}

    return router
