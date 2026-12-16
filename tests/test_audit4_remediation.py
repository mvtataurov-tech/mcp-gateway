"""Тесты исправлений четвёртого аудита (FIX(audit4-N))."""

import time
from typing import Any

import httpx
import jwt
import pytest
import respx
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa

from mcp_gateway import spec_loader
from mcp_gateway.auth import AuthRateLimitedError, GatewayAuthProvider
from mcp_gateway.config import Settings
from mcp_gateway.downstream import reset_current_client_ip, set_current_client_ip
from mcp_gateway.meta_tools import _is_forbidden_header, _safe_header_value
from mcp_gateway.preprocess import preprocess_spec
from mcp_gateway.resilience import (
    BreakerAsyncClient,
    CircuitBreaker,
    CircuitBreakerRegistry,
)
from mcp_gateway.server import _validate_startup_config
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.spec_loader import (
    MAX_SPEC_BYTES,
    check_spec_complexity,
    fetch_spec_text,
    parse_spec,
)

# --- audit4-1: YAML-бомба --------------------------------------------------------------


def _bomb(levels: int) -> str:
    text = "a: &a [x,x,x,x,x,x,x,x,x]\n"
    prev = "a"
    for name in "bcdefghijklmnop"[:levels]:
        text += f"{name}: &{name} [{','.join('*' + prev for _ in range(9))}]\n"
        prev = name
    return text


def test_yaml_bomb_rejected_fast() -> None:
    started = time.monotonic()
    with pytest.raises(ValueError, match="YAML-бомба"):
        parse_spec(_bomb(12), name="spec.yaml")
    assert time.monotonic() - started < 1.0


def test_small_alias_spec_still_accepted() -> None:
    spec = parse_spec(_bomb(3), name="spec.yaml")
    assert "d" in spec


def test_cycle_and_depth_rejected() -> None:
    cyc: list[Any] = []
    cyc.append(cyc)
    with pytest.raises(ValueError, match="цикл"):
        check_spec_complexity({"a": cyc})
    deep: Any = "x"
    for _ in range(100):
        deep = [deep]
    with pytest.raises(ValueError, match="глубина"):
        check_spec_complexity({"a": deep})


def test_preprocess_is_linear_on_shared_nodes() -> None:
    data = yaml.safe_load(_bomb(8))  # 9^8 развёрнутых узлов без мемоизации
    started = time.monotonic()
    preprocess_spec(data)
    assert time.monotonic() - started < 1.0


# --- audit4-2: потоковая загрузка с лимитом ---------------------------------------------


@respx.mock
async def test_fetch_spec_text_rejects_by_content_length() -> None:
    respx.get("https://s.test/o.json").mock(
        return_value=httpx.Response(
            200, headers={"content-length": str(MAX_SPEC_BYTES + 1)}, content=b"{}"
        )
    )
    with pytest.raises(ValueError, match="слишком большая"):
        await fetch_spec_text("https://s.test/o.json", 5.0)


@respx.mock
async def test_fetch_spec_text_stops_streaming_over_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spec_loader, "MAX_SPEC_BYTES", 1000)
    read = {"chunks": 0}

    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            for _ in range(1000):
                read["chunks"] += 1
                yield b"x" * 100

    respx.get("https://s.test/big").mock(return_value=httpx.Response(200, stream=_Stream()))
    with pytest.raises(ValueError, match="слишком большая"):
        await fetch_spec_text("https://s.test/big", 5.0)
    assert read["chunks"] < 50  # чтение остановлено, а не дочитано до конца


@respx.mock
async def test_fetch_spec_text_ok_and_retry() -> None:
    route = respx.get("https://s.test/o.json").mock(
        side_effect=[httpx.ConnectError("x"), httpx.Response(200, text='{"openapi": "3.0.3"}')]
    )
    assert "openapi" in await fetch_spec_text("https://s.test/o.json", 5.0, retries=1)
    assert route.call_count == 2


# --- audit4-3: https и allowlist для URL спек ---------------------------------------------


def test_spec_urls_need_https_and_allowed_host() -> None:
    policy = ServicePolicy(
        name="svc",
        base_url="https://svc.example.com",
        audience="a",
        spec_url="http://svc.example.com/o",
    )
    with pytest.raises(ValueError, match="https"):
        _validate_startup_config(Settings(_env_file=None, auth_enabled=False), [policy], None)  # type: ignore[call-arg]
    allowed = Settings(  # type: ignore[call-arg]
        _env_file=None, auth_enabled=False, allowed_hosts=["svc.example.com"]
    )
    ok = ServicePolicy(
        name="svc",
        base_url="https://svc.example.com",
        audience="a",
        spec_url="https://svc.example.com/o",
    )
    _validate_startup_config(allowed, [ok], None)
    evil = ServicePolicy(
        name="svc", base_url="https://svc.example.com", audience="a", spec_url="https://evil.test/o"
    )
    with pytest.raises(ValueError, match="MCP_ALLOWED_HOSTS"):
        _validate_startup_config(allowed, [evil], None)


def test_legacy_spec_url_checked_at_startup() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, auth_enabled=False, openapi_spec_url="http://spec.example.com/o.json"
    )
    with pytest.raises(ValueError, match="MCP_OPENAPI_SPEC_URL"):
        _validate_startup_config(settings, [], None)
    insecure = Settings(  # type: ignore[call-arg]
        _env_file=None,
        auth_enabled=False,
        openapi_spec_url="http://spec.example.com/o.json",
        allow_insecure_urls=True,
    )
    _validate_startup_config(insecure, [], None)


# --- audit4-4: запрещённые заголовки -----------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "X-Forwarded-For",
        "x-forwarded-host",
        "X-Real-IP",
        "Forwarded",
        "Proxy-Authorization",
        "Connection",
        "Upgrade",
        "TE",
        "Via",
        "X-User-Id",
        "X-Auth-Token",
        "Authorization",
    ],
)
def test_forbidden_headers(name: str) -> None:
    assert _is_forbidden_header(name)
    assert _safe_header_value(name, "1.2.3.4") is None


def test_custom_forbidden_headers_and_allowed_ones() -> None:
    assert _safe_header_value("X-Request-Id", "abc") == "abc"
    assert _safe_header_value("X-Request-Id", "abc", frozenset({"x-request-id"})) is None
    settings = Settings(_env_file=None, auth_enabled=False, forbidden_headers="X-A, x-b")  # type: ignore[call-arg,arg-type]
    assert settings.forbidden_headers == ["X-A", "x-b"]


# --- audit4-5: дешёвая предпроверка при блокировке ------------------------------------------

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK: dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key(), as_dict=True)
_JWK["kid"] = "a"


async def test_blocked_ip_garbage_does_not_touch_jwks_or_signature() -> None:
    fetches = {"n": 0}

    async def fetch() -> dict[str, Any]:
        fetches["n"] += 1
        return {"keys": [_JWK]}

    provider = GatewayAuthProvider(
        jwks_fetcher=fetch, audience="x", issuer_url="i", fail_limit=2, fail_window=60
    )
    ctx = set_current_client_ip("10.1.1.1")
    try:
        for _ in range(2):
            assert await provider.verify_token("garbage") is None
        base = fetches["n"]
        unknown_kid = jwt.encode(
            {"exp": time.time() + 60, "aud": "x", "iss": "i"},
            _KEY,
            algorithm="RS256",
            headers={"kid": "zzz"},
        )
        expired = jwt.encode(
            {"exp": time.time() - 999, "aud": "x", "iss": "i"},
            _KEY,
            algorithm="RS256",
            headers={"kid": "a"},
        )
        wrong_aud = jwt.encode(
            {"exp": time.time() + 60, "aud": "other", "iss": "i"},
            _KEY,
            algorithm="RS256",
            headers={"kid": "a"},
        )
        for bad in ("garbage", expired, wrong_aud):
            with pytest.raises(AuthRateLimitedError):
                await provider.verify_token(bad)
        assert fetches["n"] == base  # JWKS не запрашивался
        # правдоподобный токен с неизвестным kid проходит полную проверку (нет блокировки по форме)
        with pytest.raises(AuthRateLimitedError):
            await provider.verify_token(unknown_kid)
        good = jwt.encode(
            {"exp": time.time() + 60, "aud": "x", "iss": "i", "sub": "u"},
            _KEY,
            algorithm="RS256",
            headers={"kid": "a"},
        )
        assert await provider.verify_token(good) is not None
    finally:
        reset_current_client_ip(ctx)


# --- audit4-6: статусы отказов без глобального состояния ----------------------------------


@respx.mock
async def test_two_registries_do_not_interfere() -> None:
    strict = CircuitBreakerRegistry(count_500=True)
    lenient = CircuitBreakerRegistry(count_500=False)
    b_strict = CircuitBreaker(name="a", failure_threshold=2, recovery_timeout=60)
    b_lenient = CircuitBreaker(name="b", failure_threshold=2, recovery_timeout=60)
    strict.register(b_strict)
    lenient.register(b_lenient)
    respx.get("http://s.test/x").mock(return_value=httpx.Response(500))
    async with (
        BreakerAsyncClient(base_url="http://s.test", breaker=b_strict) as c1,
        BreakerAsyncClient(base_url="http://s.test", breaker=b_lenient) as c2,
    ):
        for _ in range(2):
            await c1.get("/x")
            await c2.get("/x")
    assert b_strict.state == "open"
    assert b_lenient.state == "closed"
