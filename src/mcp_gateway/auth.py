"""OAuth 2.1 resource server: валидация входящих Bearer-токенов.

Переиспользование FastMCP: провайдер — подкласс ``fastmcp.server.auth.AuthProvider``
и передаётся в конструктор ``FastMCP(..., auth=...)``; transport-level защита
(401 на запросах к /mcp и проброс claims в contextvar для ``get_access_token()``)
делается самим fastmcp. Кастомно — только подтверждение JWT под нашу IdP:

* JWKS с TTL-кэшем (ключи публичные, секрета нет);
* проверка iss/aud/exp/nbf + leeway;
* scopes из ``scopes`` (list) или ``scope`` (space-separated string).

Если kid из заголовка не найден в кэше — пробуем все ключи (защита от ротации,
когда JWKS обновился между подписанием и запросом). Подпись — только RS256:
в ``_parse_jwk`` явная фильтрация ``kty == \"RSA\"`` до парсинга JWK
(algorithm pinning + защита от algorithm confusion) — EC/oct/симметричные ключи
из JWKS пропускаются явно, а не по исключению pyjwt (FIX(S1), PR #4).

FIX(perf): JwksCache хранит не только сырые словари, но и уже сконвертированные
RSAAlgorithm.from_jwk → RSAPublicKey объекты — hot path verify_token на каждый
входящий запрос больше не парсит JSON и не строит RSA-кривые; конвертация
происходит один раз на fetch/ротацию JWKS. Политика логов: per-key диагностика
живёт в момент парсинга (один раз на fetch), а не в цикле перебора ключей —
иначе при атаках со случайными токенами или ротациях это N записей в I/O на
каждый запрос; финальный результат («ни один ключ не подошёл») логируется один
раз в verify_token.

FIX(4.1): условные запросы JWKS (ETag / If-None-Match). Дефолтный fetcher
(``_DefaultJwksFetcher``) запоминает ETag последнего полного ответа и шлёт его
как ``If-None-Match`` на последующих GET; 304 Not Modified не перепарсивает
документ, а только продлевает TTL кэша — меньше трафика при ротациях ключей
и периодических пробах. Legacy-контракт ``Callable[[], Awaitable[dict]]``
(инъектируемые fetcher'ы в тестах) поддерживается как прежде: JwksCache
определяет поддержку ETag по маркеру ``supports_etag``.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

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


@dataclass(frozen=True)
class JwksFetchResult:
    """Результат fetch'а JWKS с поддержкой ETag (FIX 4.1).

    ``data is None`` — IdP подтвердил наш ETag (HTTP 304 Not Modified): ключи
    не изменились, достаточно продлить TTL кэша. ``etag`` — значение заголовка
    ETag ответа; на последующих запросах уходит как If-None-Match.
    """

    data: dict[str, Any] | None
    etag: str | None = None


class EtagAwareJwksFetcher(Protocol):
    """Fetcher с поддержкой условных запросов (ETag / If-None-Match).

    Маркерный атрибут ``supports_etag`` отличает такие fetcher'ы от legacy-контракта
    ``Callable[[], Awaitable[dict]]`` (инъектируемые в тестах/внешнем коде):
    JwksCache шлёт ETag только fetcher'ам, явно заявившим о поддержке.
    """

    supports_etag: bool

    async def __call__(self, etag: str | None) -> JwksFetchResult: ...


# Fetcher'ы, которые принимает JwksCache/GatewayAuthProvider: legacy-контракт
# без аргументов либо ETag-aware (FIX 4.1). Union — обратная совместимость.
JwksFetcherLike = JwksFetcher | EtagAwareJwksFetcher


class _DefaultJwksFetcher:
    """GET JWKS-документа IdP с поддержкой ETag/If-None-Match (FIX 4.1).

    Вызываем и без аргументов (legacy-совместимость ``await fetch()``), и с etag.
    ``transport`` — точка инъекции для тестов (httpx.MockTransport); None —
    дефолтный транспорт httpx.
    """

    supports_etag = True

    def __init__(self, jwks_url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._jwks_url = jwks_url
        self._transport = transport
        # FIX(P1): один долгоживущий клиент вместо нового AsyncClient на каждый fetch
        # (экономит TLS-handshake и аллокации); создаётся лениво в рабочем loop.
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {"timeout": 10.0}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def aclose(self) -> None:
        """Закрыть общий HTTP-клиент (вызывается при остановке приложения)."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def __call__(self, etag: str | None = None) -> JwksFetchResult:
        headers = {"If-None-Match": etag} if etag else {}
        response = await self._get_client().get(self._jwks_url, headers=headers)
        if response.status_code == 304:
            # Ключи не изменились — кэш обслуживает их; продлеваем только TTL.
            return JwksFetchResult(data=None, etag=etag)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return JwksFetchResult(data=data, etag=response.headers.get("ETag"))


def _default_jwks_fetcher(
    jwks_url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> JwksFetcherLike:
    """Fetcher по умолчанию: GET JWKS-документа IdP (ETag/If-None-Match — FIX 4.1).

    Возвращает объект, вызываемый и с нулём аргументов (прежний контракт), и с
    etag; JwksCache определяет поддержку условных запросов по маркеру
    ``supports_etag``.
    """
    return _DefaultJwksFetcher(jwks_url, transport=transport)


@dataclass(frozen=True)
class JwkEntry:
    """JWK-документ + заранее сконвертированный публичный RSA-ключ.

    FIX(perf): ``public_key`` строится один раз при парсинге JWKS (fetch /
    force_refresh), а не на каждый входящий запрос в ``_try_decode`` —
    RSAAlgorithm.from_jwk парсит n/e и собирает RSAPublicNumbers, что на
    горячем пути валидации каждого HTTP-запроса заметно.

    ``public_key is None`` — ключ не сконвертировался (kty ≠ RSA по явной
    фильтрации S1, битый JWK, приватные компоненты d/p/q): запись остаётся
    в кэше для совместимости ``keys()``, но в цикле верификации пропускается.
    """

    raw: dict[str, Any]
    kid: str | None
    public_key: RSAPublicKey | None


def _parse_jwk(raw: dict[str, Any]) -> tuple[str | None, RSAPublicKey | None]:
    """JWK-словарь → (kid, сконвертированный RSAPublicKey или None).

    FIX(perf): единственное место конвертации JWK → ключ; вызывается при
    fetch/ротации JWKS, а не на каждый запрос. Per-key debug-диагностика
    («не RSA», «не публичный RSA», «битый JWK») живёт здесь — один раз на
    fetch, без I/O-шпагов в цикле перебора ключей verify_token.

    FIX(S1) (PR #4): явная фильтрация kty (algorithm confusion) ДО парсинга —
    не полагаемся на то, что pyjwt бросит исключение на non-RSA ключе: EC/oct/
    JW* ключи из JWKS пропускаются сразу, ``RSAAlgorithm.from_jwk`` вызывается
    только при ``kty == \"RSA\"``. Вместе с algorithm pinning (self._algorithm)
    это закрывает HS/RSA-confusion с обеих сторон. Порт S1 в новую архитектуру:
    раньше проверка жила в _try_decode(dict), теперь конвертация вынесена сюда.
    """
    raw_kid = raw.get("kid")
    kid = str(raw_kid) if raw_kid else None
    if raw.get("kty") != "RSA":
        logger.debug(
            "JWK kid=%s: kty=%r — не RSA, пропущен без парсинга",
            kid,
            raw.get("kty"),
        )
        return kid, None
    try:
        candidate = pyjwt.algorithms.RSAAlgorithm.from_jwk(raw)
    except (pyjwt.PyJWTError, ValueError, TypeError) as exc:
        logger.debug("JWK kid=%s: from_jwk не удался (%s)", kid, exc)
        return kid, None
    if not isinstance(candidate, RSAPublicKey):
        # FIX: pyjwt 2.15+ типизирует from_jwk как RSAPrivateKey|RSAPublicKey,
        # а decode ждёт только публичные ключи. Принимаем лишь RSAPublicKey:
        # JWKS с приватными компонентами (d/p/q) — аномалия.
        logger.debug("JWK kid=%s не является публичным RSA-ключом", kid)
        return kid, None
    return kid, candidate


class JwksCache:
    """Кэш JWKS с TTL: публичные ключи меняются редко (rotation).

    FIX(perf): хранит ``JwkEntry`` (сырой словарь + сконвертированный
    RSAPublicKey); ``keys()`` сохранён для совместимости, hot path верификации
    использует ``entries()``.

    FIX(4.1): условные запросы — ETag-aware fetcher'ы получают If-None-Match из
    последнего полного ответа; 304 Not Modified не перепарсивает документ, а
    только продлевает TTL (меньше трафика при ротациях ключей).
    """

    def __init__(self, fetcher: JwksFetcherLike, ttl_seconds: float = 300.0) -> None:
        self._fetcher = fetcher
        self._ttl = ttl_seconds
        self._entries: list[JwkEntry] | None = None
        self._expires_at: float = 0.0
        # FIX(N9): время последнего принудительного refresh (rate-limit от абьюза).
        self._last_force_at: float = 0.0
        # FIX(4.1): ETag последнего полного ответа JWKS (None — legacy-fetcher /
        # первый load; If-None-Match шлётся только когда он известен).
        self._etag: str | None = None
        # FIX(P1): single-flight — один параллельный fetch на процесс; остальные
        # либо ждут результат (холодный кэш), либо отдают устаревшие ключи.
        self._lock = asyncio.Lock()

    @property
    def has_keys(self) -> bool:
        """В кэше есть хотя бы один JWK (даже устаревший)."""
        return bool(self._entries)

    def age_info(self) -> tuple[bool, float]:
        """(есть ключи, секунд до истечения TTL; отрицательное — устарел)."""
        return self.has_keys, self._expires_at - time.monotonic()

    def _store(self, data: Any) -> int:
        """JWKS-документ → сконвертированные записи в кэш; вернуть число ключей."""
        raw = data.get("keys") if isinstance(data, dict) else None
        entries: list[JwkEntry] = []
        for key in raw or []:
            if not isinstance(key, dict):
                continue
            kid, public_key = _parse_jwk(key)
            entries.append(JwkEntry(raw=key, kid=kid, public_key=public_key))
        self._entries = entries
        return len(entries)

    async def _fetch(self) -> JwksFetchResult:
        """Один fetch → нормализованный результат (данные + etag); 304 → data=None.

        FIX(4.1): ETag-aware fetcher'ы (маркер ``supports_etag``) получают наш
        ETag как If-None-Match; legacy-контракт вызывается без аргументов, и его
        dict-результат нормализуется в JwksFetchResult.
        """
        fetcher = self._fetcher
        if getattr(fetcher, "supports_etag", False):
            # ETag шлём только когда в кэше есть что подтверждать: на холодном
            # старте (entries=None) If-None-Match не к чему приложить.
            etag = self._etag if self._entries else None
            return await cast(EtagAwareJwksFetcher, fetcher)(etag)
        raw = await cast(JwksFetcher, fetcher)()
        if isinstance(raw, JwksFetchResult):
            return raw
        return JwksFetchResult(data=raw)

    def _apply(self, result: JwksFetchResult, now: float) -> int | None:
        """Применить результат fetch'а к кэшу; None — 304 (ключи не изменились)."""
        if result.data is None:
            # FIX(4.1): 304 Not Modified — ключи те же, продлеваем только TTL.
            self._expires_at = now + self._ttl
            logger.debug("JWKS 304 Not Modified — ключи не изменились, TTL продлён")
            return None
        count = self._store(result.data)
        self._etag = result.etag
        self._expires_at = now + self._ttl
        return count

    async def _ensure_fresh(self) -> None:
        """Fetch по TTL-истечении; сбой fetch'а → короткий backoff (без storm)."""
        if time.monotonic() < self._expires_at:
            return
        # FIX(P1): single-flight. Пока кто-то уже обновляет JWKS, запросы с
        # непустым (устаревшим) кэшем не ждут IdP, а используют старые ключи.
        if self._lock.locked() and self._entries:
            return
        async with self._lock:
            now = time.monotonic()
            # Double-check: пока ждали лок, fetch мог завершить другой запрос.
            # FIX: disjunct `_entries is None` обходил backoff при пустом кэше —
            # холодный старт с недоступным IdP давал storm на каждом вызове.
            # Начальный _expires_at=0.0 сам гарантирует первый fetch; после сбоя
            # уважаем короткий backoff независимо от наличия закэшированных ключей.
            if now < self._expires_at:
                return
            try:
                result = await self._fetch()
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
                count = self._apply(result, now)
                if count is not None:
                    logger.debug("JWKS обновлён: %d ключей", count)

    async def keys(self) -> list[dict[str, Any]]:
        """Сырые JWK-словари (совместимость контракта; hot path — entries())."""
        await self._ensure_fresh()
        return [entry.raw for entry in (self._entries or [])]

    async def entries(self) -> list[JwkEntry]:
        """Сконвертированные ключи — горячий путь верификации JWT."""
        await self._ensure_fresh()
        return list(self._entries or [])

    async def force_refresh(self) -> bool:
        """FIX(N9): принудительное обновление JWKS (ротация ключа / неизвестный kid).

        Не чаще ``_JWKS_FORCE_REFRESH_MIN_INTERVAL`` — шторм случайных kid не
        дёргает IdP чаще интервала. При сбое fetch'а уважаем backoff (как keys()).

        FIX(4.1): запрос условный (If-None-Match) для ETag-aware fetcher'ов;
        304 Not Modified означает, что ключи не изменились — кэш продлён, но
        перепарсен не был.
        Возвращает True, если кэш реально обновлён (304 → False: повторный поиск
        kid в тех же ключах бессмысленен).
        """
        now = time.monotonic()
        if now - self._last_force_at < _JWKS_FORCE_REFRESH_MIN_INTERVAL:
            return False
        self._last_force_at = now
        async with self._lock:  # FIX(P1): не параллелим с плановым обновлением
            try:
                result = await self._fetch()
            except Exception as exc:  # noqa: BLE001 — любой сбой fetch'а → backoff
                logger.warning(
                    "JWKS force_refresh failed (%s); повтор не раньше чем через %.0fs",
                    exc,
                    _JWKS_ERROR_BACKOFF_SECONDS,
                )
                self._expires_at = now + _JWKS_ERROR_BACKOFF_SECONDS
                return False
            count = self._apply(result, now)
        if count is not None:
            logger.debug("JWKS принудительно обновлён: %d ключей", count)
        return count is not None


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
        jwks_fetcher: JwksFetcherLike | None = None,
        jwks_url: str | None = None,
        issuer_url: str | None = None,
        audience: str | None = None,
        algorithm: str = "RS256",
        # FIX(3.4): дефолт 10 вместо 30 секунд — leeway расширяет окно replay
        # для уже истёкших токенов (протухший на N секунд принимается ещё N +
        # leeway). Источник истины в проде — Settings.jwt_leeway (MCP_JWT_LEEWAY);
        # дефолт конструктора выровнен по нему.
        leeway: int = 10,
        jwks_cache_ttl: float = 300.0,
    ) -> None:
        # FIX: fastmcp 2.14+ AuthProvider.__init__ задаёт base_url/required_scopes
        # и служебные поля (_mcp_path/_resource_url) — без вызова super() они
        # отсутствуют и get_routes()/middleware падают на AttributeError.
        super().__init__()
        if jwks_fetcher is None and not jwks_url:
            raise ValueError("Нужен jwks_fetcher или jwks_url")
        self._jwks_fetcher = jwks_fetcher or _default_jwks_fetcher(str(jwks_url))
        self._jwks = JwksCache(self._jwks_fetcher, ttl_seconds=jwks_cache_ttl)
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
        kid_str = str(kid) if kid else None
        entries = await self._jwks.entries()
        candidates = (
            [entry for entry in entries if entry.kid == kid_str] if kid_str else list(entries)
        )
        # FIX(N9): kid не найден в кэше → один принудительный refresh → повторный
        # поиск (ротация ключа подхватывается сразу). Всё ещё нет — текущее
        # поведение (fallback на все ключи). force_refresh rate-limited от абьюза.
        if kid_str and not candidates and await self._jwks.force_refresh():
            entries = await self._jwks.entries()
            candidates = [entry for entry in entries if entry.kid == kid_str]
        if not candidates:
            # Ротация: kid ещё не в кэше — пробуем все известные ключи.
            candidates = list(entries)

        for entry in candidates:
            claims = self._try_decode(access_token, entry)
            if claims is None:
                continue
            return AccessToken(
                token=access_token,
                claims=claims,
                client_id=str(claims.get("client_id") or claims.get("sub") or "unknown"),
                scopes=_extract_scopes(claims),
            )
        # FIX(logging): единственный лог про неудачу — здесь (один раз на
        # запрос), а не per-key внутри цикла: при N ключах и атаке/ротации
        # per-key debug спамил бы I/O.
        logger.debug("JWT не подтверждён ни одним ключом JWKS (kid=%s)", kid)
        return None

    def _try_decode(self, token: str, entry: JwkEntry) -> dict[str, Any] | None:
        """Декодирует токен заранее сконвертированным JWK; None — не подошёл.

        FIX(perf): RSAAlgorithm.from_jwk убран из горячего пути — ключ уже
        сконвертирован в JwksCache при fetch/ротации (см. ``_parse_jwk``);
        на каждый запрос остаётся только pyjwt.decode с проверкой подписи.

        FIX(S1): фильтрация kty ≠ RSA выполнена в ``_parse_jwk`` ДО from_jwk
        (порт PR #4 в JwkEntry-архитектуру) — здесь non-RSA ключ приходит уже
        с ``public_key is None`` и пропускается без работы.

        FIX(logging): per-key logger.debug убраны — «не RSA»/«не публичный
        RSA» диагностируются один раз при парсинге, а ошибка декодирования не
        логируется вовсе (финальный результат фиксирует verify_token).

        FIX(3.2): явная проверка nbf после decode. В ``options={"require": ...}``
        nbf намеренно НЕ добавлен — не все IdP ставят этот claim, и require
        отклонил бы валидные токены без него (отсутствующий nbf — не ошибка).
        pyjwt валидирует nbf при decode с учётом leeway, но проверка
        продублирована явно: если decode когда-нибудь пойдёт с options,
        ослабляющими верификацию claim'ов, окно для «ещё не активированных»
        токенов (pre-dated replay) не откроется.
        """
        if entry.public_key is None:
            return None  # kty ≠ RSA / битый JWK — залогировано при парсинге
        try:
            claims: dict[str, Any] = pyjwt.decode(
                token,
                entry.public_key,
                algorithms=[self._algorithm],
                audience=self._audience or None,
                issuer=self._issuer_url or None,
                leeway=self._leeway,
                options={"require": ["exp"]},
            )
        except pyjwt.PyJWTError:
            # Ожидаемый путь (просроченный токен / чужая подпись / другой
            # ключ из fallback-перебора) — не ошибка infra, детализация по
            # каждому ключу только шумела бы в логах.
            return None
        if not isinstance(claims, dict):
            return None
        # FIX(3.2): nbf в будущем (дальше leeway) — токен ещё не активен.
        nbf = claims.get("nbf")
        if isinstance(nbf, (int, float)) and nbf > time.time() + self._leeway:
            return None
        return claims

    async def jwks_probe(self) -> None:
        """Readiness-проба (FIX(P1)): достаточно непустого кэша ключей.

        Без отдельного сетевого запроса: при недоступном IdP, но уже
        загруженных ключах под остаётся готовым (проверка токенов работает).
        Пустой кэш (холодный старт без IdP) → not ready.
        """
        await self._jwks.keys()
        if not self._jwks.has_keys:
            raise RuntimeError("JWKS не загружен (кэш ключей пуст)")

    async def aclose(self) -> None:
        """Закрыть общий HTTP-клиент JWKS-fetcher'а (cleanup-стек)."""
        closer = getattr(self._jwks_fetcher, "aclose", None)
        if callable(closer):
            await closer()

    async def handle_auth_error(self, context: Any, error: Exception) -> Response:
        """401/403 JSON для агента: понятный error_description без stacktrace."""
        message = str(error) or "Неверный или просроченный access token"
        status = 403 if "scope" in message.lower() else 401
        # FIX(B10): IdP/JWKS недоступен — это 503, а не «неверный токен» (клиент
        # не должен выбрасывать валидный токен и перелогиниваться).
        if isinstance(error, (httpx.HTTPError, ConnectionError, TimeoutError)):
            status = 503
            message = "Сервис аутентификации временно недоступен"
        return JSONResponse(
            {
                "error": "invalid_token",
                "error_description": message[:300],
            },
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
