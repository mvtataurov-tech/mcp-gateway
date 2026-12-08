"""Основной MCP-сервер mcp-gateway.

Собирает FastMCP-сервер и монтирует его Streamable HTTP транспорт
в ASGI-приложение (FastAPI) вместе с health-эндпоинтами. Путь — ``/mcp``.
"""

import logging

import uvicorn
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP

from .config import get_settings
from .health import get_health_router

logger = logging.getLogger(__name__)


def create_server() -> FastMCP:
    """Создаёт и настраивает экземпляр FastMCP (без глобального состояния)."""
    server = FastMCP("mcp-gateway")
    # TODO: чтение OpenAPI-спеки (settings.openapi_spec_url) и
    # динамическая регистрация MCP-инструментов из эндпоинтов.
    return server


def create_app() -> FastAPI:
    """Создаёт основное ASGI-приложение (FastAPI) для запуска через uvicorn."""
    app = FastAPI(title="mcp-gateway", description="MCP Streamable HTTP Gateway")

    # Streamable HTTP транспорт MCP (не stdio). Starlette пробрасывает
    # lifespan смонтированного приложения вверх, поэтому session manager
    # стартанёт вместе с корнем.
    app.mount("/mcp", create_server().streamable_http_app())

    # Health check эндпоинты: /health и /ready.
    app.include_router(get_health_router())

    return app


def main() -> None:
    """Точка входа: запуск сервера через uvicorn."""
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    logger.info("Starting mcp-gateway on %s:%s", settings.host, settings.port)

    app = create_app()
    uvicorn.run(app, host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
