"""Per-service httpx-клиент: Bearer от имени пользователя + resilience.

Event hook на запрос добавляет ``Authorization`` из контекста текущего
MCP-вызова (``get_access_token()`` — contextvar, который заполняет fastmcp):

1. REQUIRED_SCOPES: у вызывающего должен быть хотя бы один из обязательных
   scopes gateway'а (иначе InsufficientScopesError до похода к IdP).
2. Rate limit по client_id (+ namespace сервиса) — backend off|local|redis.
3. Scopes по методу: GET/HEAD → scopes_read, остальные → scopes_write.
4. Token exchange (subject = входящий токен пользователя) через breaker+retry;
   ретраятся только транспортные ошибки и 5xx IdP (RetryableTokenExchangeError);
   tenant из claims уходит в ключ кэша обменного токена.

Без auth-контекста (dev-mode, фоновые задачи) запрос идёт без Bearer —
passthrough. Токены в логах не фигурируют: hook логирует только на уровне
TokenExchangeClient (префикс cache-key).

FIX(fragile-import): ``get_access_token`` резолвится один раз лениво по списку
известных путей импорта (результат кэшируется, включая провал); при полном
провале — явный logger.error и fallback на прямой парсинг Authorization из
Request Starlette (``get_http_request``), чтобы переезд символа в новой версии
fastmcp не превращал gateway в silent passthrough без Bearer.
"""

import importlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from .resilience import CircuitBreaker, retry_async
from .service_policy import ServicePolicy
from .token_exchange import (
    RetryableTokenExchangeError,
    ServiceToken,
    TokenExchangeClient,
)

logger = logging.getLogger(__name__)


class RateLimitedError(RuntimeError):
    """Rate limit вызывающего исчерпан — до похода в downstream-сервис."""

    def __init__(self, client_id: str, retry_after: float) -> None:
        super().__init__(
            f"Rate limit для {client_id} исчерпан; повторите через ~{retry_after:.0f}s"
        )
        self.client_id = client_id
        self.retry_after = retry_after


class InsufficientScopesError(RuntimeError):
    """У вызывающего нет ни одного из обязательных scopes gateway'а.

    Текст — actionable-подсказка для LLM: какие scopes нужны и что есть.
    """

    def __init__(self, service: str, required: Sequence[str], granted: Sequence[str]) -> None:
        super().__init__(
            f"Недостаточно scopes для вызова сервиса '{service}': нужен один из "
            f"[{', '.join(required)}]; у вызывающего токена есть "
            f"[{', '.join(granted) or 'ничего из требуемых'}]. "
            "Запросите недостающий scope на IdP (token с audience gateway'а)."
        )
        self.service = service
        self.required = tuple(required)


# --- Резолв access-токена из MCP-контекста -------------------------------------------


@dataclass(frozen=True)
class _FallbackAccessToken:
    """Минимальный AccessToken-эквивалент для fallback-пути.

    client_id/scopes/claims намеренно отсутствуют: без верифицированного JWT
    идентичность неизвестна — rate limiter увидит ``anonymous``, проверка
    required_scopes сработает консервативно (пропускает только сервисы без
    обязательных scopes), tenant не определится.
    """

    token: str


# Известные пути импорта get_access_token по версиям fastmcp; перебираются при
# первом резолве, результат кэшируется (включая провал — повторять importlib на
# каждый запрос незачем). Новый путь в будущей версии fastmcp добавляется сюда.
_GET_ACCESS_TOKEN_IMPORTS: tuple[tuple[str, str], ...] = (
    ("fastmcp.server.dependencies", "get_access_token"),  # fastmcp >= 2.x
)

_get_access_token_fn: Callable[[], Any] | None = None
_import_resolved = False


def _resolve_get_access_token() -> Callable[[], Any] | None:
    """Ленивый резолв get_access_token; результат кэшируется (включая провал).

    FIX(fragile-import): прежний ``try/except ImportError`` глотал переезд
    символа в новой версии fastmcp молча на КАЖДОМ запросе — gateway тихо
    деградировал до passthrough без Bearer (деградация была видна только по
    401 от downstream). Теперь провал резолва логируется явным logger.error
    один раз и переключает hook на fallback-путь.

    Loop-safety: гонка первого вызова безопасна — в теле нет await, поэтому
    параллельные корутины не вытесняют друг друга внутри цикла; повторный
    расчёт (теоретически возможный при гонке до установки флага) идемпотентен.
    """
    global _get_access_token_fn, _import_resolved
    if not _import_resolved:
        for module_path, attr in _GET_ACCESS_TOKEN_IMPORTS:
            try:
                module = importlib.import_module(module_path)
            except ImportError:
                continue
            candidate = getattr(module, attr, None)
            if callable(candidate):
                _get_access_token_fn = candidate
                break
        else:
            # for-else: ни один путь не дал callable — явный сигнал, а не
            # silent-failure (видим в логах сразу, не только по 401 downstream).
            logger.error(
                "fastmcp: get_access_token не найден ни по одному известному пути %s — "
                "включаю fallback на парсинг Authorization из Request Starlette; "
                "проверьте совместимость версии fastmcp",
                [path for path, _ in _GET_ACCESS_TOKEN_IMPORTS],
            )
        _import_resolved = True
    return _get_access_token_fn


def _token_from_starlette_request() -> _FallbackAccessToken | None:
    """Fallback: Bearer-токен из Authorization заголовка Request'а Starlette.

    FastMCP под Streamable HTTP исполняет tool-вызовы внутри ASGI-request, а
    ``get_http_request`` отдаёт Starlette Request из contextvar'ов сервера —
    парсим заголовок напрямую, без зависимости от get_access_token.

    Возвращает None, если fallback-импорт недоступен, HTTP-контекста нет вовсе
    (stdio/dev-mode) или заголовок не Bearer. Идентичность (client_id/scopes/
    claims) из голого токена не восстанавливается — см. _FallbackAccessToken.
    """
    try:
        from fastmcp.server.dependencies import get_http_request
    except ImportError:  # pragma: no cover — сборка fastmcp без dependencies
        return None
    try:
        request = get_http_request()
    except Exception:  # noqa: BLE001 — нет HTTP-контекста ≠ падение запроса
        return None
    headers = getattr(request, "headers", None)
    header = str(headers.get("authorization", "")) if headers is not None else ""
    scheme, _, raw_token = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = raw_token.strip()
    return _FallbackAccessToken(token=token) if token else None


def _current_access_token() -> Any | None:
    """AccessToken из контекста fastmcp либо None (вне MCP-вызова).

    Порядок: get_access_token (кэшированный резолв по списку путей импорта) →
    fallback на парсинг Authorization из Request Starlette. None — когда
    auth-контекста нет вовсе (dev-mode, фоновые задачи) или обе ветки не
    сработали.
    """
    getter = _resolve_get_access_token()
    if getter is not None:
        try:
            return getter()
        except Exception:  # noqa: BLE001 — нет контекста ≠ падение запроса
            return None
    return _token_from_starlette_request()


def make_service_client(
    policy: ServicePolicy,
    token_exchange: TokenExchangeClient | None = None,
    *,
    rate_limiter: Any | None = None,
    breaker: CircuitBreaker | None = None,
    required_scopes: Sequence[str] = (),
) -> httpx.AsyncClient:
    """AsyncClient для сервиса с auth-hook'ом (base_url из политики)."""

    async def _attach_auth(request: httpx.Request) -> None:
        access = _current_access_token()
        token_value = getattr(access, "token", None)
        if access is None or not token_value:
            return  # dev-mode / нет auth-контекста — passthrough

        client_id = str(getattr(access, "client_id", None) or "anonymous")

        # Scopes gateway'а: хотя бы один из required_scopes (шаг 1 ТЗ).
        if required_scopes:
            granted = {str(scope) for scope in (getattr(access, "scopes", None) or [])}
            if not granted & set(required_scopes):
                raise InsufficientScopesError(policy.name, list(required_scopes), sorted(granted))

        if rate_limiter is not None:
            result = await rate_limiter.check(client_id)
            if not result.allowed:
                raise RateLimitedError(client_id, result.retry_after)

        scopes = policy.scopes_for_method(request.method)
        claims = getattr(access, "claims", None) or {}
        raw_tenant = claims.get("tenant_id") if hasattr(claims, "get") else None
        tenant = str(raw_tenant) if raw_tenant else None

        async def _exchange() -> ServiceToken:
            assert token_exchange is not None  # гарантировано вызывающим
            return await retry_async(
                lambda: token_exchange.get_service_token(
                    subject_token=str(token_value),
                    audience=policy.audience,
                    scopes=scopes,
                    tenant=tenant,
                ),
                attempts=policy.max_retries,
                # Повторяем только безопасное: транспорт и 5xx IdP.
                retry_on=(httpx.TransportError, RetryableTokenExchangeError),
            )

        service_token = await (breaker.call(_exchange) if breaker is not None else _exchange())
        request.headers["Authorization"] = f"Bearer {service_token.access_token}"

    kwargs: dict[str, Any] = {
        "timeout": policy.timeout,
        "event_hooks": {"request": [_attach_auth]},
    }
    if policy.base_url:
        kwargs["base_url"] = policy.base_url
    return httpx.AsyncClient(**kwargs)