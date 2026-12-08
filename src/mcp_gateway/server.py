"""Основной MCP-сервер mcp-gateway.

Собирает FastMCP-сервер и монтирует его в ASGI-приложение вместе с
health-эндпоинтами. Транспорт — Streamable HTTP (не stdio), путь ``/mcp``.
"""

import logging

import uvicorn
from fastapi import FastAPI
from fastmcp import FastMCP

from mcp_gateway.config import Settings
from mcp_gateway.health import create_health_router

logger = logging.getLogger(__name__)


def create_server(settings: Settings | None = None) -> FastMCP:
    """Создаёт и настраивает экземпляр FastMCP.

    Без глобального состояния: настройки передаются явно, что упрощает
    тестирование. Реальная регистрация инструментов из OpenAPI-спеки
    (``settings.openapi_spec_url``) появится позже.
    """
    settings = settings or Settings()
    server = FastMCP(name="mcp-gateway")

    # TODO: загрузить OpenAPI-спеку по settings.openapi_spec_url и
    # динамически зарегистрировать MCP-инструменты из эндпоинтов.
    logger.info("Created MCP server 'mcp-gateway' (spec: %s)", settings.openapi_spec_url)
    return server


def create_app(settings: Settings | None = None) -> FastAPI:
    """Собирает корневое ASGI-приложение.

    Структура маршрутов:
        - ``/mcp``   — Streamable HTTP транспорт MCP;
        - ``/health`` / ``/ready`` — health checks.

    Starlette пробрасывает lifespan смонтированного приложения вверх,
    поэтому session manager MCP стартанёт вместе с корнем.
    """
    settings = settings or Settings()
    server = create_server(settings)

    # Streamable HTTP транспорт FastMCP (path="mcp" -> монтируем на /mcp).
    mcp_app = server.http_app(path="/mcp")

    app = FastAPI(title="mcp-gateway", docs_url=None, redoc_url=None)
    app.router.mount("/mcp", mcp_app)
    app.include_router(create_health_router(settings))
    return app


def main() -> None:
    """Точка входа: запуск сервера через uvicorn."""
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info("Starting mcp-gateway on %s:%s", settings.host, settings.port)
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
