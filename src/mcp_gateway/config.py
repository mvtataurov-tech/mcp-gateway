"""Настройки приложения через pydantic-settings.

Читает переменные окружения с префиксом ``MCP_`` (например, ``MCP_PORT=9000``)
и/или файл ``.env``. Фабрика ``get_settings()`` с lru_cache гарантирует,
что парсинг окружения происходит один раз за процесс.
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # SettingsConfigDict вместо class-based Config (deprecated в pydantic v2).
    model_config = SettingsConfigDict(
        env_prefix="MCP_",
        env_file=".env",
        extra="ignore",
    )

    host: str = "0.0.0.0"
    port: int = 8080
    openapi_spec_url: str
    redis_url: str | None = None
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    # openapi_spec_url — обязательное поле, приходит из окружения
    # (MCP_OPENAPI_SPEC_URL). Статически mypy этого не видит, поэтому
    # точечный ignore вместо default-заглушки, скрывающей опечатки в env.
    return Settings()  # type: ignore[call-arg]
