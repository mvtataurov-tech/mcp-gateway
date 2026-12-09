"""Health check эндпоинты.

- ``GET /health`` — liveness: процесс жив, отдаёт 200 всегда.
- ``GET /ready``  — readiness: кэшированная OpenAPI-спека загружена и,
  если настроен, пингуется Redis.

Фабрика ``get_health_router()`` возвращает роутер без глобального состояния:
проверку спеки передают колбэком из ``create_app()``.
"""

import logging
from collections.abc import Callable

from fastapi import APIRouter

from .config import get_settings

logger = logging.getLogger(__name__)


def get_health_router(spec_ready: Callable[[], bool] | None = None) -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health_check() -> dict[str, str]:
        """Liveness probe: процесс жив."""
        return {"status": "ok"}

    @router.get("/ready")
    async def readiness_check() -> dict[str, Any]:  # noqa: F821 — см. импорт ниже
        """Readiness probe: спека загружена + Redis (если настроен)."""
        if spec_ready is not None and not spec_ready():
            return {"status": "not_ready", "error": "OpenAPI-спека не загружена"}

        settings = get_settings()
        if settings.redis_url:
            try:
                # Ленивый импорт: redis нужен только если настроен redis_url.
                import redis.asyncio as redis

                client = redis.from_url(settings.redis_url)
                await client.ping()
                await client.aclose()
            except Exception as e:  # noqa: BLE001 — любая ошибка = not ready
                logger.error("Redis readiness check failed: %s", e)
                return {"status": "not_ready", "error": str(e)}

        return {"status": "ready"}

    return router
