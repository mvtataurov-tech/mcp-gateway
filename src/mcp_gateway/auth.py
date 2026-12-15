"""OAuth 2.1 resource server: валидация входящих Bearer-токенов.

Переиспользование FastMCP: провайдер — подкласс ``fastmcp.server.auth.AuthProvider``
и передаётся в конструктор ``FastMCP(..., auth=...)``; transport-level защита
(401 на запросах к /mcp и проброс claims в contextvar для ``get_access_token()``)
делается самим fastmcp. Кастомно — только подтверждение JWT под нашу IdP:

* JWKS с TTL-кэшем (ключи публичные, секрета нет);
* проверка iss/aud/exp + leeway;
* scopes из ``scopes`` (list) или ``scope`` (space-separated string).

Если kid из заголовка не найден в кэше — пробуем все ключи (защита от ротации,
когда JWKS обновился между подписанием и запросом). Подпись — только RS256:
в ``_try_decode`` явная фильтрация ``kty == "RSA"`` до парсинга JWK
(algorithm pinning + защита от algorithm confusion) — EC/oct/симметричные ключи
из JWKS пропускаются явно, а не по исключению pyjwt.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import jwt as pyjwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastmcp.server.auth import AccessToken, AuthProvider
from starlette.responses import JSONResponse, Response

from .config import Settings

logger = logging.getLogger(__name__)

JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]

# FIX: короткий backoff при сбое fetch'а JWKS (защита от JWKS storm): пока IdP
# недоступен, кэш не дёргает его на каждом входящем запросе.
_JWKS_ERROR_BACKOFF_SECONDS = 10.0
# FIX(N9): минимальный интервал между принудительными обновлениями JWKS (при
# неизвестном kid). Переиспользует величину backoff'а — защита от абьюза
# случайными kid: шторм не дёргает IdP чаще этого интервала.
_JWKS_FORCE_REFRESH_MIN_INTERVAL = _JWKS_ERROR_BACKOFF_SECONDS


def _default_jwks_fetcher(jwks_url: str) -> JwksFetcher:
    """Fetcher по умолчанию: GET JWKS-документа IdP свежим AsyncClient."""

    async def fetch() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(jwks_url)
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            return data

    return fetch


class JwksCache:
    """Кэш JWKS с TTL: публичные ключи меняются редко (rotation)."""

    def __init__(self, fetcher: JwksFetcher, ttl_seconds: float = 300.0) -> None:
        self._fetcher = fetcher
        self._ttl = ttl_seconds
        self._keys: list[dict[str, Any]] | None = None
        self._expires_at: float = 0.0
        # FIX(N9): время последнего принудительного refresh (rate-limit от абьюза).
        self._last_force_at: float = 0.0

    async def keys(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        # FIX: disjunct `_keys is None` обходил backoff при пустом кэше —
        # холодный старт с недоступным IdP давал storm на каждом вызове keys().
        # Начальный _expires_at=0.0 сам гарантирует первый fetch; после сбоя
        # уважаем короткий backoff независимо от наличия закэшированных ключей.
        if now >= self._expires_at:
            try:
                data = await self._fetcher()
            except Exception as exc:  # noqa: BLE001 — любой сбой fetch'а → backoff
                # FIX: JWKS storm — при ошибке _fetcher (таймаут IdP) _expires_at
                # не обновлялся, и каждый новый вызов keys() лавинообразно шёл
                # в IdP. Короткий backoff снижает нагрузку до восстановления;
                # ранее закэшированные ключи продолжают обслуживать запросы.
                logger.warning(
                    "JWKS fetch failed (%s); повтор не раньше чем через %.0fs",
                    exc,
                    _JWKS_ERROR_BACKOFF_SECONDS,
                )
                self._expires_at = now + _JWKS_ERROR_BACKOFF_SECONDS
            else:
                raw = data.get("keys") if isinstance(data, dict) else None
                self._keys = [key for key in (raw or []) if isinstance(key, dict)]
                self._expires_at = now + self._ttl
                logger.debug("JWKS обновлён: %d ключей", len(self._keys))
        return self._keys or []

    async def force_refresh(self) -> bool:
        """FIX(N9): принудительное обновление JWKS (ротация ключа / неизвестный kid).

        Не чаще ``_JWKS_FORCE_REFRESH_MIN_INTERVAL`` — шторм случайных kid не
        дёргает IdP чаще интервала. При сбое fetch'а уважаем backoff (как keys()).
        Возвращает True, если кэш реально обновлён.
        """
        now = time.monotonic()
        if now - self._last_force_at < _JWKS_FORCE_REFRESH_MIN_INTERVAL:
            return False
        self._last_force_at = now
        try:
            data = await self._fetcher()
        except Exception as exc:  # noqa: BLE001 — любой сбой fetch'а → backoff
            logger.warning(
                "JWKS force_refresh failed (%s); повтор не раньше чем через %.0fs",
                exc,
                _JWKS_ERROR_BACKOFF_SECONDS,
            )
            self._expires_at = now + _JWKS_ERROR_BACKOFF_SECONDS
            return False
        raw = data.get("keys") if isinstance(data, dict) else None
        self._keys = [key for key in (raw or []) if isinstance(key, dict)]
        self._expires_at = now + self._ttl
        logger.debug("JWKS принудительно обновлён: %d ключей", len(self._keys))
        return True


def _extract_scopes(claims: dict[str, Any]) -> list[str]:
    """Scopes из ``scopes`` (list) или ``scope`` (space-separated), иначе []."""
    scopes = claims.get("scopes")
    if isinstance(scopes, list):
        return [str(scope) for scope in scopes]
    scope = claims.get("scope")
    if isinstance(scope, str) and scope.strip():
        return scope.split()
    return []


class GatewayAuthProvider(AuthProvider):
    """JWT-провайдер: RS256 + JWKS(IdP), audience — наш resource identifier.

    Реализует единственный абстрактный метод ``verify_token`` базового
    AuthProvider; остальное (401/WWW-Authenticate, проброс claims) делает fastmcp.
    """

    def __init__(
        self,
        *,
        jwks_fetcher: JwksFetcher | None = None,
        jwks_url: str | None = None,
        issuer_url: str | None = None,
        audience: str | None = None,
        algorithm: str = "RS256",
        leeway: int = 30,
        jwks_cache_ttl: float = 300.0,
    ) -> None:
        # FIX: fastmcp 2.14+ AuthProvider.__init__ задаёт base_url/required_scopes
        # и служебные поля (_mcp_path/_resource_url) — без вызова super() они
        # отсутствуют и get_routes()/middleware падают на AttributeError.
        super().__init__()
        if jwks_fetcher is None and not jwks_url:
            raise ValueError("Нужен jwks_fetcher или jwks_url")
        self._jwks = JwksCache(
            jwks_fetcher or _default_jwks_fetcher(str(jwks_url)),
            ttl_seconds=jwks_cache_ttl,
        )
        self._issuer_url = issuer_url
        self._audience = audience
        self._algorithm = algorithm
        self._leeway = leeway

    async def verify_token(self, access_token: str) -> AccessToken | None:
        """Подтверждает JWT и возвращает AccessToken либо None (→ 401).

        FIX: fastmcp 2.14+ переименовал VerifiedToken → AccessToken
        (модель SDK: token/client_id/scopes + claims); старый импорт
        ломал старт сервера (ImportError).
        """
        try:
            header = pyjwt.get_unverified_header(access_token)
        except pyjwt.PyJWTError:
            return None

        kid = header.get("kid")
        keys = await self._jwks.keys()
        candidates = [key for key in keys if key.get("kid") == kid] if kid else list(keys)
        # FIX(N9): kid не найден в кэше → один принудительный refresh → повторный
        # поиск (ротация ключа подхватывается сразу). Всё ещё нет — текущее
        # поведение (fallback на все ключи). force_refresh rate-limited от абьюза.
        if kid and not candidates and await self._jwks.force_refresh():
            keys = await self._jwks.keys()
            candidates = [key for key in keys if key.get("kid") == kid]
        if not candidates:
            # Ротация: kid ещё не в кэше — пробуем все известные ключи.
            candidates = list(keys)

        for jwk in candidates:
            claims = self._try_decode(access_token, jwk)
            if claims is None:
                continue
            return AccessToken(
                token=access_token,
                claims=claims,
                client_id=str(claims.get("client_id") or claims.get("sub") or "unknown"),
                scopes=_extract_scopes(claims),
            )
        logger.debug("JWT не подтверждён ни одним ключом JWKS (kid=%s)", kid)
        return None

    def _try_decode(self, token: str, jwk: dict[str, Any]) -> dict[str, Any] | None:
        """Декодирует токен одним JWK; None — ключ/claims не подошли.

        FIX(S1): явная фильтрация kty (algorithm confusion) ДО парсинга — не
        полагаемся на то, что pyjwt бросит исключение на non-RSA ключе: EC/oct/JW*
        ключи из JWKS пропускаются сразу, ``RSAAlgorithm.from_jwk`` вызывается
        только при ``kty == "RSA"``. Вместе с algorithm pinning (self._algorithm)
        это закрывает HS/RSA-confusion с обеих сторон.
        """
        if jwk.get("kty") != "RSA":
            logger.debug(
                "JWK kid=%s: kty=%r — не RSA, пропущен без парсинга",
                jwk.get("kid"),
                jwk.get("kty"),
            )
            return None
        try:
            key = pyjwt.algorithms.RSAAlgorithm.from_jwk(jwk)
            # FIX: pyjwt 2.15+ типизирует from_jwk как RSAPrivateKey|RSAPublicKey,
            # а decode ждёт только публичные ключи. Принимаем лишь RSAPublicKey:
            # JWKS с приватными компонентами (d/p/q) — аномалия, не используем.
            if not isinstance(key, RSAPublicKey):
                logger.debug("JWK kid=%s не является публичным RSA-ключом", jwk.get("kid"))
                return None
            claims: dict[str, Any] = pyjwt.decode(
                token,
                key,
                algorithms=[self._algorithm],
                audience=self._audience or None,
                issuer=self._issuer_url or None,
                leeway=self._leeway,
                options={"require": ["exp"]},
            )
        except pyjwt.PyJWTError as exc:
            logger.debug("JWK kid=%s не подошёл: %s", jwk.get("kid"), exc)
            return None
        if not isinstance(claims, dict):
            return None
        return claims

    async def handle_auth_error(self, context: Any, error: Exception) -> Response:
        """401/403 JSON для агента: понятный error_description без stacktrace."""
        message = str(error) or "Неверный или просроченный access token"
        status = 403 if "scope" in message.lower() else 401
        return JSONResponse(
            {"error": "invalid_token", "error_description": message[:300]},
            status_code=status,
            headers={"WWW-Authenticate": "Bearer"},
        )


def build_auth_provider(settings: Settings) -> AuthProvider | None:
    """Фабрика провайдера из настроек.

    ``None`` (dev-mode без Bearer) — если auth выключен или не задан JWKS-URL;
    предупреждение уходит в лог, сервер стартует. Секрета нет: JWKS публичный.
    """
    if not settings.auth_enabled:
        logger.info("Auth выключен (MCP_AUTH_ENABLED=false) — dev-mode")
        return None
    if not settings.oidc_jwks_url:
        # FIX: без JWKS-URL auth_enabled=true теперь проходит валидатор Settings
        # только при явном MCP_DEV_MODE=true — деградация осознанная, не тихая.
        logger.warning(
            "MCP_OIDC_JWKS_URL не задан (dev_mode=True) — MCP-сервер стартует без Bearer-защиты"
        )
        return None
    return GatewayAuthProvider(
        jwks_url=settings.oidc_jwks_url,
        issuer_url=settings.oidc_issuer_url,
        audience=settings.resource_audience,
        algorithm=settings.jwt_algorithm,
        leeway=settings.jwt_leeway,
        jwks_cache_ttl=float(settings.jwks_cache_ttl),
    )
