"""Настройки приложения через pydantic-settings.

Читает переменные окружения с префиксом ``MCP_`` (например, ``MCP_PORT=9000``)
и/или файл ``.env``. Фабрика ``get_settings()`` с lru_cache гарантирует,
что парсинг окружения происходит один раз за процесс.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    host: str = "0.0.0.0"
    port: int = 8080
    openapi_spec_url: str
    redis_url: str | None = None
    log_level: str = "INFO"

    class Config:
        env_prefix = "MCP_"
        env_file = ".env"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
