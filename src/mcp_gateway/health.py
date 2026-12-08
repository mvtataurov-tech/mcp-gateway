"""Health check эндпоинты.

- ``GET /health`` — liveness: процесс жив, отдаёт 200 всегда.
- ``GET /ready``  — readiness: проверяет внешние зависимости (Redis,
  если он настроен) и отдаёт 503 при недоступности.
"""

import logging

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse

from mcp_gateway.config import Settings

logger = logging.getLogger(__name__)


async def ping_redis(redis_url: str) -> None:
    """Пингует Redis. Бросает исключение при недоступности.

    Вынесена на уровень модуля, чтобы её можно было подменить в тестах
    через ``monkeypatch.setattr("mcp_gateway.health.ping_redis", ...)``.
    """
    # Ленивый импорт: redis нужен только если настроен redis_url.
    from redis.asyncio import Redis

    client = Redis.from_url(redis_url)
    try:
        await client.ping()
    finally:
        await client.aclose()


def create_health_router(settings: Settings) -> APIRouter:
    """Роутер с health-эндпоинтами, привязанный к конкретным настройкам."""
    router = APIRouter(tags=["health"])

    @router.get("/health")
    async def health() -> dict[str, str]:
        """Liveness probe: процесс жив."""
        return {"status": "ok"}

    @router.get("/ready")
    async def ready() -> JSONResponse:
        """Readiness probe: проверяем внешние зависимости."""
        if settings.redis_url is None:
            # Redis не настроен — проверять нечего.
            return JSONResponse({"status": "ready"})

        try:
            await ping_redis(settings.redis_url)
        except Exception as exc:  # noqa: BLE001 — любая ошибка = not ready
            logger.warning("Readiness check failed (redis): %s", exc)
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "error": str(exc)},
            )
        return JSONResponse({"status": "ready"})

    return router


def create_health_app(settings: Settings | None = None) -> FastAPI:
    """Отдельное ASGI-приложение только с health-эндпоинтами.

    Удобно для standalone-запуска или smoke-тестов.
    """
    settings = settings or Settings()
    app = FastAPI(title="mcp-gateway-health", docs_url=None, redoc_url=None)
    app.include_router(create_health_router(settings))
    return app
