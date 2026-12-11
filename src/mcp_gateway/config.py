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

    # Источник OpenAPI-спеки: локальный файл или URL (путь приоритетнее).
    # Оба опциональны: если ни один не задан (или загрузка упала), сервер
    # стартует только с meta-tools, а /ready отдаёт not_ready.
    openapi_spec_url: str | None = None
    openapi_spec_path: str | None = None

    redis_url: str | None = None
    log_level: str = "INFO"

    # Лимиты шейпера ответов (invoke_operation и meta-tools).
    max_response_chars: int = 16000  # ~4000 токенов (грубо 1 токен ≈ 4 символа)
    default_list_limit: int = 20
    request_timeout: float = 30.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
