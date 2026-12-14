"""Token exchange (RFC 8693) до IdP + кэш обменных токенов.

Вызовы вниз идут от имени пользователя/клиента: входящий Bearer используется
как ``subject_token``, а сервису выдаётся новый токен с ``audience=<сервис>``
и его scopes. Кэш — Redis (shared между репликами, stateless-гейтвей) или
in-process fallback для одиночной реплики.

Аутентификация клиента перед IdP — стратегия: client_secret_basic (дефолт),
client_secret_post (dev); private_key_jwt/mTLS — интерфейс + заглушки под
тестовый стенд недели 3. Ошибки IdP маппятся в LLM-friendly текст без токенов;
5xx помечаются retryable (безопасный повтор идемпотентного grant).

Гигиена секретов:
  * client_id/client_secret — только из env (MCP_TOKEN_EXCHANGE_*), не в коде;
  * ключ кэша строится из SHA-256 subject-токена — сам subject в Redis не светится;
  * в логах — лишь префикс cache-key, audience и scopes.
"""

import base64
import hashlib
import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

GRANT_TYPE_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE_ACCESS = "urn:ietf:params:oauth:token-type:access_token"
REQUESTED_TOKEN_TYPE_ACCESS = "urn:ietf:params:oauth:token-type:access_token"
_CACHE_PREFIX = "mcp-gw:tx:"
# Пол обменных токенов в кэше: даже если IdP врёт про expires_in — не кладём надолго.
_MIN_TTL_SECONDS = 30

# Подсказки для LLM по кодам ошибок IdP (RFC 8693 §2.5): без токенов и stacktrace.
_ERROR_HINTS: dict[str, str] = {
    "invalid_grant": (
        "subject_token отклонён IdP (истёк или не подходит для обмена) — "
        "обновите входящий Bearer-токен"
    ),
    "invalid_scope": (
        "запрошены scopes, не разрешённые этому клиенту/сервису — проверьте "
        "scopes политики сервиса и права клиента на IdP"
    ),
    "unauthorized_client": (
        "gateway-клиент не авторизован на token exchange — проверьте "
        "MCP_TOKEN_EXCHANGE_CLIENT_ID/SECRET и grant type на IdP"
    ),
    "invalid_target": (
        "целевая audience неизвестна IdP — проверьте audience в политике сервиса"
    ),
    "unsupported_grant_type": (
        "IdP не поддерживает grant_type=token-exchange для этого клиента — "
        "включите его в настройках клиента"
    ),
}


class TokenExchangeError(RuntimeError):
    """IdP отклонил обмен или вернул мусор. Токена в сообщении нет."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RetryableTokenExchangeError(TokenExchangeError):
    """5xx IdP: обмен можно безопасно повторить (grant идемпотентен).

    Выделен в подкласс, чтобы ``retry_async`` фильтровал по типу и не трогал
    прикладные 4xx (invalid_grant/invalid_scope — повтор бессмысленен).
    """


@dataclass(frozen=True)
class ServiceToken:
    """Обменный токен для конкретного downstream-сервиса."""

    access_token: str
    expires_at: float  # unix time


class TokenCache(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl_seconds: int) -> None: ...


class MemoryTokenCache:
    """In-process кэш (одна реплика / тесты). TTL — по monotonic-часам.

    ⚠️ Не production-ready для N реплик: каждый pod кэширует у себя и ходит
    на IdP независимо. Production — RedisTokenCache (MCP_REDIS_URL).
    """

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if time.monotonic() >= expires_at:
            del self._data[key]
            return None
        return value

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self._data[key] = (value, time.monotonic() + max(1, int(ttl_seconds)))


class RedisTokenCache:
    """Redis-кэш: общий для всех реплик K8s (stateless-требование недели 2)."""

    def __init__(self, redis_url: str) -> None:
        import redis.asyncio as aioredis  # ленивый импорт: нужен только с Redis

        self._client = aioredis.from_url(redis_url)

    async def get(self, key: str) -> str | None:
        value = await self._client.get(_CACHE_PREFIX + key)
        if isinstance(value, bytes):
            return value.decode()
        return value

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        await self._client.set(_CACHE_PREFIX + key, value, ex=max(1, int(ttl_seconds)))

    async def aclose(self) -> None:
        await self._client.aclose()


def make_token_cache(redis_url: str | None) -> TokenCache:
    """Redis при настроенном URL, иначе in-process fallback."""
    if redis_url:
        return RedisTokenCache(redis_url)
    logger.warning(
        "REDIS_URL не задан — кэш обменных токенов in-memory "
        "(не production-ready для нескольких реплик)"
    )
    return MemoryTokenCache()


def _cache_key(subject_token: str, audience: str, scopes: Sequence[str]) -> str:
    """Ключ из хэша subject-токена + audience + отсортированных scopes.

    Сам subject-токен в ключ не попадает — только его SHA-256 (пересечение
    пользователя/клиента и целевого токена без утечки секрета в Redis).
    """
    subject_hash = hashlib.sha256(subject_token.encode()).hexdigest()[:32]
    material = f"{subject_hash}|{audience}|{' '.join(sorted(scopes))}"
    return hashlib.sha256(material.encode()).hexdigest()


def _redact(body: str, limit: int = 200) -> str:
    """Тело ошибки IdP — обрезаем; токенов в error-ответах не бывает."""
    return (body or "").strip()[:limit]


# --- Стратегии аутентификации gateway-клиента перед IdP ---------------------


class ClientAuthenticator(Protocol):
    """Способ аутентификации клиента на token endpoint IdP.

    Возвращает либо заголовки запроса, либо поля формы — в зависимости от
    способа (basic → Authorization header; post → client_id/secret в теле).
    """

    def auth_headers(self) -> dict[str, str]: ...
    def auth_form_fields(self) -> dict[str, str]: ...


class BasicClientAuth:
    """client_secret_basic (RFC 6749 §2.3.1) — дефолт для прода."""

    def __init__(self, client_id: str, client_secret: str) -> None:
        self._client_id = client_id
        self._client_secret = client_secret

    def auth_headers(self) -> dict[str, str]:
        raw = f"{self._client_id}:{self._client_secret}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}

    def auth_form_fields(self) -> dict[str, str]:
        return {}


class PostClientAuth:
    """client_secret_post — только для dev/тестовых стендов без TLS-терминации."""

    def __init__(self, client_id: str, client_secret: str) -> None:
        self._client_id = client_id
        self._client_secret = client_secret

    def auth_headers(self) -> dict[str, str]:
        return {}

    def auth_form_fields(self) -> dict[str, str]:
        return {"client_id": self._client_id, "client_secret": self._client_secret}


class PrivateKeyJwtClientAuth:
    """Задел под private_key_jwt (неделя 3+): интерфейс готов, реализация —
    когда появится тестовый стенд с JWKS клиента и ключом в Secret/KMS."""

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id

    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError(
            "private_key_jwt ещё не реализован: нужен клиентский ключ из env/KMS "
            "и подписанный JWT-assertion в поле client_assertion"
        )

    def auth_form_fields(self) -> dict[str, str]:
        return {"client_id": self._client_id}


class MtlsClientAuth:
    """Задел под mTLS: клиентский сертификат подаётся на уровне httpx-transport'а
    (ssl_context/cert); стратегия лишь маркирует выбор и не добавляет данных."""

    def auth_headers(self) -> dict[str, str]:
        raise NotImplementedError(
            "mTLS: нужен AsyncClient с cert=/ssl_context на транспортном уровне"
        )

    def auth_form_fields(self) -> dict[str, str]:
        return {}


def make_client_authenticator(
    kind: str, *, client_id: str, client_secret: str | None = None
) -> ClientAuthenticator:
    """Фабрика стратегии из MCP_TOKEN_EXCHANGE_CLIENT_AUTH."""
    normalized = (kind or "basic").strip().lower()
    if normalized == "basic":
        return BasicClientAuth(client_id, client_secret or "")
    if normalized in ("post", "client_secret_post"):
        return PostClientAuth(client_id, client_secret or "")
    if normalized == "private_key_jwt":
        return PrivateKeyJwtClientAuth(client_id)
    if normalized == "mtls":
        return MtlsClientAuth()
    raise ValueError(
        f"Неизвестный MCP_TOKEN_EXCHANGE_CLIENT_AUTH={kind!r} "
        "(basic | post; private_key_jwt/mtls — заглушки)"
    )


def _exchange_error(response: httpx.Response) -> TokenExchangeError:
    """Ошибка IdP → понятный текст для LLM + retryable-класс по статусу.

    Токенов в error-ответах OAuth не бывает; тело обрезаем на всякий случай.
    """
    code: str | None = None
    try:
        payload: Any = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            code = str(payload["error"])
    except ValueError:
        pass
    hint = _ERROR_HINTS.get(code or "", "см. error_description IdP ниже")
    message = (
        f"Token exchange отклонён (HTTP {response.status_code}, "
        f"error={code or 'unknown'}): {hint}"
    )
    detail = _redact(response.text)
    if detail:
        message = f"{message}. Ответ IdP: {detail}"
    if response.status_code >= 500:
        return RetryableTokenExchangeError(message, status_code=response.status_code)
    return TokenExchangeError(message, status_code=response.status_code)


class TokenExchangeClient:
    """Обмен subject-токена на токен конкретного сервиса (RFC 8693).

    Client-авторизация к IdP — стратегия ``ClientAuthenticator`` (по умолчанию
    HTTP Basic). Кэш учитывает leeway и потолок TTL: токен кладётся с
    ``min(expires_in - leeway, max_cache_ttl)``, чтобы не отдать почти
    истёкший токен и не пережить ротацию ключей надолго.
    """

    def __init__(
        self,
        *,
        token_url: str,
        client_id: str,
        client_secret: str,
        http_client: httpx.AsyncClient | None = None,
        cache: TokenCache | None = None,
        leeway: int = 30,
        client_auth: ClientAuthenticator | None = None,
        max_cache_ttl: int | None = None,
    ) -> None:
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=10.0)
        self._cache = cache
        self._leeway = leeway
        self._client_auth = client_auth or BasicClientAuth(client_id, client_secret)
        self._max_cache_ttl = max_cache_ttl

    async def get_service_token(
        self, subject_token: str, audience: str, scopes: Sequence[str]
    ) -> ServiceToken:
        key = _cache_key(subject_token, audience, tuple(scopes))

        if self._cache is not None:
            cached = await self._cache.get(key)
            if cached is not None:
                try:
                    data: dict[str, Any] = json.loads(cached)
                    if float(data["expires_at"]) > time.time():
                        return ServiceToken(
                            access_token=str(data["access_token"]),
                            expires_at=float(data["expires_at"]),
                        )
                except (ValueError, KeyError, TypeError):
                    logger.debug("Битая запись кэша обменного токена: key=%s…", key[:12])

        form = {
            "grant_type": GRANT_TYPE_TOKEN_EXCHANGE,
            "subject_token": subject_token,
            "subject_token_type": SUBJECT_TOKEN_TYPE_ACCESS,
            "requested_token_type": REQUESTED_TOKEN_TYPE_ACCESS,
            "audience": audience,
            "scope": " ".join(scopes),
        }
        form.update(self._client_auth.auth_form_fields())

        response = await self._client.post(
            self._token_url,
            data=form,
            headers=self._client_auth.auth_headers(),
        )

        if response.status_code >= 400:
            raise _exchange_error(response)

        payload: dict[str, Any] = response.json()
        access_token = str(payload.get("access_token") or "")
        if not access_token:
            raise TokenExchangeError("IdP вернул ответ без access_token")
        expires_in = int(payload.get("expires_in") or 300)

        token = ServiceToken(access_token=access_token, expires_at=time.time() + expires_in)
        if self._cache is not None:
            ttl = max(_MIN_TTL_SECONDS, expires_in - self._leeway)
            if self._max_cache_ttl is not None:
                ttl = min(ttl, self._max_cache_ttl)
            await self._cache.set(
                key,
                json.dumps({"access_token": access_token, "expires_at": token.expires_at}),
                ttl_seconds=ttl,
            )
        logger.info(
            "token exchange ok: audience=%s scopes=%s key=%s…",
            audience,
            sorted(scopes),
            key[:12],
        )
        return token

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
