"""Настройки приложения через pydantic-settings.

Значения читаются из переменных окружения с префиксом ``MCP_``
(например, ``MCP_PORT=9000``) и/или из файла ``.env``.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки mcp-gateway.

    Создаётся явно (без глобального singleton-кеша), чтобы сервер
    оставался тестируемым: тесты просто передают свой экземпляр Settings.
    """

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
