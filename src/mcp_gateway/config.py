"""Настройки приложения через pydantic-settings.

Читает переменные окружения с префиксом ``MCP_`` (например, ``MCP_PORT=9000``)
и/или файл ``.env``. Фабрика ``get_settings()`` с lru_cache гарантирует,
что парсинг окружения происходит один раз за процесс.

Секреты (client secret token exchange) приходят только из env / K8s Secret —
в коде и .env.example их нет, только пустые плейсхолдеры.
"""

from functools import lru_cache

from pydantic import field_validator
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

    # Источник OpenAPI-спеки (legacy single-spec путь): файл или URL.
    openapi_spec_url: str | None = None
    openapi_spec_path: str | None = None

    redis_url: str | None = None
    log_level: str = "INFO"

    # Лимиты шейпера ответов (invoke_operation и meta-tools).
    max_response_chars: int = 16000  # ~4000 токенов (грубо 1 токен ≈ 4 символа)
    default_list_limit: int = 20
    request_timeout: float = 30.0

    # --- OAuth 2.1 resource server (входящий Bearer) ---
    auth_enabled: bool = True
    oidc_issuer_url: str | None = None       # iss, который проверяем
    oidc_jwks_url: str | None = None         # JWKS IdP (публичные ключи)
    resource_audience: str = "mcp-gateway"   # aud: наш resource identifier
    jwt_algorithm: str = "RS256"
    jwks_cache_ttl: int = 300                # секунд
    jwt_leeway: int = 30                     # допуск clock skew, секунд

    # Scopes, обязательные для вызова tools (MCP_REQUIRED_SCOPES="a,b").
    # Пустой список = не проверять (полагается только на транспортный auth).
    required_scopes: list[str] = []

    # --- Token exchange до IdP (исходящие токены сервисам) ---
    token_exchange_url: str | None = None        # token endpoint IdP
    token_exchange_client_id: str | None = None
    token_exchange_client_secret: str | None = None  # только env/Secret, не код
    token_exchange_leeway: int = 30              # TTL кэша = expires_in - leeway
    # Стратегия аутентификации клиента перед IdP:
    #   basic — client_secret_basic (дефолт); post — client_secret_post (dev);
    #   private_key_jwt / mtls — интерфейс готов, реализация на неделе 3+.
    token_exchange_client_auth: str = "basic"
    # Потолок TTL кэша обменных токенов: min(expires_in - leeway, max_ttl).
    token_cache_max_ttl: int = 300

    # --- Distributed rate limit (Redis) ---
    rate_limit_rpm: int = 120                   # запросов вниз в минуту на client_id
    rate_limit_window: int = 60                 # размер окна, секунд

    # --- Per-service auth policies ---
    services_config_path: str | None = None     # YAML со списком сервисов

    @field_validator("required_scopes", mode="before")
    @classmethod
    def _split_required_scopes(cls, value: object) -> object:
        """``MCP_REQUIRED_SCOPES="a,b"`` → ``["a", "b"]``.

        Env — всегда строка; pydantic-settings пытается распарсить complex-поле
        как JSON и при неудаче отдаёт сырую строку сюда.
        """
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
