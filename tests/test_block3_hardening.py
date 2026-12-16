"""Блок 3 аудита (среднеприоритетные security-фиксы, точечные правки).

  * 3.1 BasicClientAuth процент-кодирует client_id/client_secret перед
      конкатенацией пары в Basic-аутентификации (RFC 6749 §2.3.1);
  * 3.2 GatewayAuthProvider явно проверяет nbf: токен с nbf в будущем
      (> leeway) отклоняется, отсутствие claim'а — не ошибка;
  * 3.3 /ready переиспользует Redis-соединение state-бэкендов через
      redis_client_provider (ping без aclose); без провайдера — legacy-путь
      с отдельным RespClient (ping + aclose в finally);
  * 3.4 дефолтный jwt_leeway = 10 секунд + переопределение MCP_JWT_LEEWAY;
  * 3.5 _exchange_error: error_description не копируется в сообщение целиком —
      только стандартизованные подсказки _ERROR_HINTS либо обрезка до 50
      печатных символов (_safe_error_detail).

asyncio_mode=auto (pyproject.toml) — декораторы не нужны.
"""

import base64
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_gateway.auth import GatewayAuthProvider
from mcp_gateway.config import Settings, get_settings
from mcp_gateway.health import get_health_router
from mcp_gateway.token_exchange import (
    BasicClientAuth,
    RetryableTokenExchangeError,
    TokenExchangeClient,
    _exchange_error,
    _safe_error_detail,
)

REDIS_URL = "redis://localhost:6379/0"


# --- 3.1 URL-encode секретов в BasicClientAuth ----------------------------------


def test_basic_client_auth_percent_encodes_special_chars() -> None:
    """client_id со «:»/«@» и секрет с пробелом — пара не ломается (RFC 6749 §2.3.1)."""
    auth = BasicClientAuth("gw:client@corp", "s3/cret value")
    header = auth.auth_headers()["Authorization"]
    assert header.startswith("Basic ")
    raw = base64.b64decode(header.removeprefix("Basic ")).decode()
    encoded_id = quote("gw:client@corp", safe="")
    encoded_secret = quote("s3/cret value", safe="")
    # Единственный «:» в decoded-паре — разделитель client_id/client_secret.
    assert raw == f"{encoded_id}:{encoded_secret}"
    assert raw.count(":") == 1


def test_basic_client_auth_plain_credentials_unchanged() -> None:
    """Алфавитно-цифровые креды кодируются тождественно (обратная совместимость)."""
    auth = BasicClientAuth("gw-client", "test-only-secret")
    header = auth.auth_headers()["Authorization"]
    raw = base64.b64decode(header.removeprefix("Basic ")).decode()
    assert raw == "gw-client:test-only-secret"


async def test_exchange_sends_percent_encoded_basic_auth() -> None:
    """End-to-end: спецсимвольные креды уходят в IdP процент-закодированными."""
    captured: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 300})

    client = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw:client@corp",
        client_secret="s3/cret value",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        client_auth=BasicClientAuth("gw:client@corp", "s3/cret value"),
    )
    await client.get_service_token("subj", "aud", ["read"])

    header = captured[0].headers["Authorization"]
    raw = base64.b64decode(header.removeprefix("Basic ")).decode()
    assert raw == f"{quote('gw:client@corp', safe='')}:{quote('s3/cret value', safe='')}"


# --- 3.2 Проверка nbf в JWT ------------------------------------------------------


def _provider(jwks: dict[str, Any]) -> GatewayAuthProvider:
    async def fetch() -> dict[str, Any]:
        return jwks

    return GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )


async def test_missing_nbf_accepted(jwks: dict[str, Any], make_token: Callable[..., str]) -> None:
    """Не все IdP ставят nbf — отсутствие claim'а не должно ломать валидацию."""
    provider = _provider(jwks)
    verified = await provider.verify_token(make_token())  # дефолтная фабрика без nbf
    assert verified is not None


async def test_future_nbf_rejected(jwks: dict[str, Any], make_token: Callable[..., str]) -> None:
    """nbf в будущем (дальше leeway) — токен ещё не активен → 401."""
    provider = _provider(jwks)
    token = make_token({"nbf": int(time.time()) + 3600})
    assert await provider.verify_token(token) is None


async def test_nbf_beyond_default_leeway_rejected(
    jwks: dict[str, Any], make_token: Callable[..., str]
) -> None:
    """Регрессия 3.4: nbf = now + 15s при дефолтном leeway=10 — отклонён.

    При старом дефолте leeway=30 такой токен принимался бы сразу (окно replay).
    """
    provider = _provider(jwks)
    token = make_token({"nbf": int(time.time()) + 15})
    assert await provider.verify_token(token) is None


async def test_past_nbf_accepted(jwks: dict[str, Any], make_token: Callable[..., str]) -> None:
    """nbf в прошлом — нормальный токен подтверждается (контракт не сломан)."""
    provider = _provider(jwks)
    token = make_token({"nbf": int(time.time()) - 60})
    assert await provider.verify_token(token) is not None


# --- 3.4 jwt_leeway: дефолт и переопределение ---------------------------------------


def test_jwt_leeway_default_is_ten() -> None:
    """Дефолт 10s: окно replay истёкших токенов сужено с 30s (FIX(3.4))."""
    settings = Settings(_env_file=None, dev_mode=True)  # type: ignore[call-arg]
    assert settings.jwt_leeway == 10


def test_jwt_leeway_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP_JWT_LEEWAY по-прежнему переопределяет дефолт."""
    monkeypatch.setenv("MCP_JWT_LEEWAY", "45")
    get_settings.cache_clear()
    try:
        assert get_settings().jwt_leeway == 45
    finally:
        get_settings.cache_clear()


# --- 3.3 Переиспользование Redis-соединения в /ready ------------------------------


class _SharedRedisStub:
    """Заглушка общего соединения бэкенда со счётчиками ping/aclose."""

    def __init__(self, *, healthy: bool = True) -> None:
        self._healthy = healthy
        self.pings = 0
        self.acloses = 0

    async def ping(self) -> bool:
        self.pings += 1
        if not self._healthy:
            raise ConnectionError("connection refused")
        return True

    async def aclose(self) -> None:
        self.acloses += 1


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Health-роутер читает get_settings(); сервер без JWKS → явный dev-mode."""
    monkeypatch.setenv("MCP_DEV_MODE", "true")
    get_settings.cache_clear()


def _mock_redis_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Настройки с backend=redis — Redis обязателен для readiness."""

    def mock_settings() -> Settings:
        settings = get_settings()
        settings.token_cache_backend = "redis"
        settings.redis_url = REDIS_URL
        return settings

    monkeypatch.setattr("mcp_gateway.health.get_settings", mock_settings)


def _router_app(**kwargs: Any) -> TestClient:
    app = FastAPI()
    kwargs.setdefault("spec_ready", lambda: True)
    app.include_router(get_health_router(**kwargs))
    return TestClient(app)


def test_ready_reuses_shared_redis_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Провайдер отдал клиент бэкенда → ping по TTL, aclose НЕ вызывается.

    Соединение принадлежит state-бэкенду (закрывается его cleanup-стеком),
    поэтому /ready не открывает и не закрывает своё на каждую проверку.
    """
    _mock_redis_settings(monkeypatch)
    stub = _SharedRedisStub()

    test_client = _router_app(redis_client_provider=lambda: stub, checks_cache_ttl=60.0)
    first = test_client.get("/ready")
    second = test_client.get("/ready")

    assert first.status_code == 200
    assert first.json() == second.json() == {"status": "ready"}
    assert stub.pings == 1  # второй /ready — из кэша проверок
    assert stub.acloses == 0  # чужое соединение не закрываем


def test_ready_shared_redis_down_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ping общего соединения падает → not_ready (503), ошибка с причиной."""
    _mock_redis_settings(monkeypatch)
    stub = _SharedRedisStub(healthy=False)

    response = _router_app(redis_client_provider=lambda: stub).get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert "connection refused" in body["error"]


def test_ready_provider_none_falls_back_to_dedicated_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Провайдер вернул None → legacy-путь: свой RespClient, закрытый в finally."""
    _mock_redis_settings(monkeypatch)
    stub = _SharedRedisStub()

    class StubRespClient:
        @staticmethod
        def from_url(url: str) -> Any:
            assert url == REDIS_URL
            return stub

    monkeypatch.setattr("mcp_gateway.health.RespClient", StubRespClient)

    response = _router_app(redis_client_provider=lambda: None).get("/ready")

    assert response.status_code == 200
    assert stub.pings == 1
    assert stub.acloses == 1  # выделенное под пробу соединение закрывается


# --- 3.5 Ужесточение _redact / error_description ----------------------------------


def test_known_error_code_drops_description() -> None:
    """Код покрыт _ERROR_HINTS → в сообщении только стандартизованная подсказка."""
    response = httpx.Response(
        401,
        json={
            "error": "invalid_grant",
            "error_description": "subject token eyJhbGciOiJSUzI1NiJ9.p..c отклонён",
        },
    )
    message = str(_exchange_error(response))
    assert "invalid_grant" in message
    assert "обновите входящий Bearer-токен" in message  # подсказка из _ERROR_HINTS
    assert "eyJhbGciOiJSUzI1NiJ9" not in message  # свободный текст не копируется


def test_unknown_error_code_truncates_description_to_50() -> None:
    """Неизвестный код → описание как диагностика, но не длиннее 50 символов."""
    response = httpx.Response(
        400, json={"error": "weird_idp_code", "error_description": "X" * 300}
    )
    message = str(_exchange_error(response))
    assert "weird_idp_code" in message
    assert "X" * 50 in message
    assert "X" * 51 not in message


def test_non_json_body_generic_message_retryable() -> None:
    """Сырое тело (stack trace/html) не попадает в сообщение — только статус."""
    response = httpx.Response(502, text="<html>Traceback... secret=abc</html>")
    error = _exchange_error(response)
    assert isinstance(error, RetryableTokenExchangeError)
    message = str(error)
    assert "некорректный ответ" in message
    assert "secret=abc" not in message


def test_safe_error_detail_strips_control_chars() -> None:
    """Log injection: переводы строк и управляющие символы выкидываются."""
    detail = _safe_error_detail(None, "first\r\nsecond\tthird\x00 " + "y" * 100)
    assert detail is not None
    assert len(detail) <= 50
    for ch in ("\r", "\n", "\t", "\x00"):
        assert ch not in detail


def test_safe_error_detail_non_string_ignored() -> None:
    """error_description не-строкового типа (число/dict от кривого IdP) — None."""
    assert _safe_error_detail(None, 12345) is None
    assert _safe_error_detail("invalid_grant", {"nested": "x"}) is None
