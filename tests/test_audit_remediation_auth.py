"""Тесты аудита: JWKS, token exchange, индекс/поиск, загрузка спек."""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx
import jwt
import pytest
import respx
from fastmcp import FastMCP

from mcp_gateway.auth import GatewayAuthProvider, JwksCache
from mcp_gateway.index import build_index, search_operations
from mcp_gateway.meta_tools import register_meta_tools
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.services_server import load_policy_spec
from mcp_gateway.token_exchange import TokenExchangeClient, TokenExchangeError


def _provider(jwks: dict[str, Any]) -> GatewayAuthProvider:
    async def fetch() -> dict[str, Any]:
        return jwks

    return GatewayAuthProvider(
        jwks_fetcher=fetch, audience="mcp-gateway", issuer_url="https://idp.test"
    )


# --- nbf ----------------------------------------------------------------------------


async def test_future_nbf_rejected_and_past_nbf_accepted(
    jwks: dict[str, Any], make_token: Callable[..., str]
) -> None:
    p = _provider(jwks)
    assert await p.verify_token(make_token({"nbf": int(time.time()) + 3600})) is None
    assert await p.verify_token(make_token({"nbf": int(time.time()) - 60})) is not None


# --- JWKS single-flight / stale-while-revalidate -------------------------------------


async def test_jwks_single_flight_on_cold_cache(jwks: dict[str, Any]) -> None:
    calls = 0

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return jwks

    cache = JwksCache(fetch, ttl_seconds=300)
    await asyncio.gather(*(cache.entries() for _ in range(30)))
    assert calls == 1
    assert cache.has_keys


async def test_jwks_stale_served_while_refreshing(jwks: dict[str, Any]) -> None:
    gate = asyncio.Event()
    calls = 0

    async def fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls > 1:
            await gate.wait()
        return jwks

    cache = JwksCache(fetch, ttl_seconds=0.01)
    await cache.entries()
    await asyncio.sleep(0.05)
    refresher = asyncio.create_task(cache.entries())
    await asyncio.sleep(0.02)
    stale = await asyncio.wait_for(cache.entries(), timeout=1)
    assert stale
    gate.set()
    await refresher


async def test_jwks_probe_uses_cache_not_network(jwks: dict[str, Any]) -> None:
    p = _provider(jwks)
    await p.jwks_probe()
    await p.aclose()

    async def empty() -> dict[str, Any]:
        return {"keys": []}

    bad = GatewayAuthProvider(
        jwks_fetcher=empty, audience="mcp-gateway", issuer_url="https://idp.test"
    )
    with pytest.raises(RuntimeError):
        await bad.jwks_probe()


# --- handle_auth_error -> 503 -------------------------------------------------------


@pytest.mark.parametrize("exc", [httpx.ConnectError("x"), ConnectionError("x"), TimeoutError("x")])
async def test_idp_outage_is_503(exc: Exception, jwks: dict[str, Any]) -> None:
    resp = await _provider(jwks).handle_auth_error(None, exc)
    assert resp.status_code == 503


# --- token exchange ----------------------------------------------------------------


def _subject(exp_in: int | None = 3600, sub: str = "u1") -> str:
    claims: dict[str, Any] = {"sub": sub}
    if exp_in is not None:
        claims["exp"] = int(time.time()) + exp_in
    return jwt.encode(claims, "k" * 32, algorithm="HS256")


def _client(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> TokenExchangeClient:
    return TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw",
        client_secret="s",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        **kw,
    )


async def test_tx_single_flight() -> None:
    calls = 0

    async def idp(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 300})

    c = _client(idp)  # type: ignore[arg-type]
    toks = await asyncio.gather(*(c.get_service_token(_subject(), "aud", ["r"]) for _ in range(20)))
    assert {t.access_token for t in toks} == {"t"}
    assert calls == 1


async def test_tx_cancelled_waiter_does_not_break_others() -> None:
    async def idp(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.1)
        return httpx.Response(200, json={"access_token": "t", "expires_in": 300})

    c = _client(idp)  # type: ignore[arg-type]
    subj = _subject()
    first = asyncio.create_task(c.get_service_token(subj, "aud", ["r"]))
    second = asyncio.create_task(c.get_service_token(subj, "aud", ["r"]))
    await asyncio.sleep(0.02)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (await second).access_token == "t"


@pytest.mark.parametrize("bad", [0, -5, True, "nan", "inf", "abc"])
async def test_tx_bad_expires_in_rejected(bad: Any) -> None:
    def idp(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "t", "expires_in": bad})

    with pytest.raises(TokenExchangeError):
        await _client(idp).get_service_token(_subject(), "aud", ["r"])


async def test_tx_float_string_expires_in_ok() -> None:
    def idp(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "t", "expires_in": "3600.0"})

    tok = await _client(idp).get_service_token(_subject(), "aud", ["r"])
    assert tok.expires_at > time.time() + 3000


# --- index / search ----------------------------------------------------------------

SPEC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "t", "version": "1"},
    "components": {
        "parameters": {
            "Cid": {"name": "cid", "in": "path", "required": True, "schema": {"type": "string"}}
        }
    },
    "paths": {
        "/customers/{cid}/orders": {
            "parameters": [{"$ref": "#/components/parameters/Cid"}],
            "get": {
                "operationId": "listCustomerOrders",
                "summary": "List orders of customer",
                "responses": {"200": {"description": "ok"}},
            },
        },
        "/orders": {
            "post": {
                "operationId": "createOrder",
                "summary": "Create order",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {"type": "object"}}},
                },
                "responses": {"200": {"description": "ok"}},
            }
        },
    },
}


def test_b1_multiword_search_and_camelcase() -> None:
    ops = build_index(SPEC)
    names = [o.operation_id for o in search_operations(ops, "list customer orders")]
    assert names and names[0] == "listCustomerOrders"
    assert [o.operation_id for o in search_operations(ops, "customer orders list")]


def test_b1_service_filter_exact() -> None:
    ops = build_index(SPEC)
    assert not search_operations(ops, "orders", service="ord")


def test_path_level_ref_parameters_merged() -> None:
    op = next(o for o in build_index(SPEC) if o.operation_id == "listCustomerOrders")
    assert any(p.get("name") == "cid" for p in op.parameters)


def _tools(handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    client = httpx.AsyncClient(base_url="http://api.test", transport=httpx.MockTransport(handler))
    return register_meta_tools(FastMCP("t"), operations=build_index(SPEC), client=client)


async def test_invoke_unknown_args_and_missing_path_and_dotdot() -> None:
    hits: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        hits.append(r)
        return httpx.Response(200, json={})

    t = _tools(h)
    r = await t.invoke("listCustomerOrders", {})
    assert r["error"] == "missing_path_params"
    r = await t.invoke("listCustomerOrders", {"cid": ".."})
    assert r["error"] == "invalid_path_param"
    r = await t.invoke("listCustomerOrders", {"cid": "1", "bogus": 1})
    assert r["error"] == "unknown_arguments"
    assert hits == []


async def test_invoke_empty_required_body_sent() -> None:
    hits: list[httpx.Request] = []

    def h(r: httpx.Request) -> httpx.Response:
        hits.append(r)
        return httpx.Response(200, json={"ok": True})

    t = _tools(h)
    await t.invoke("createOrder", {})
    assert len(hits) == 1
    assert hits[0].content == b"{}"


# --- S8 / B5: загрузка спеки сервиса -----------------------------------------------


@respx.mock
async def test_s8_oversized_spec_url_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_gateway.spec_loader as sl

    monkeypatch.setattr(sl, "MAX_SPEC_BYTES", 100)
    respx.get("http://svc.test/spec.yaml").mock(
        return_value=httpx.Response(200, content=b"openapi: 3.0.3\n" + b"#" * 500)
    )
    pol = ServicePolicy(
        name="svc",
        base_url="http://svc.test",
        audience="a",
        spec_url="http://svc.test/spec.yaml",
    )
    assert await load_policy_spec(pol) is None


@respx.mock
async def test_b5_transient_failure_retried() -> None:
    route = respx.get("http://svc.test/spec.json").mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(200, json={"openapi": "3.0.3", "info": {}, "paths": {}}),
        ]
    )
    pol = ServicePolicy(
        name="svc",
        base_url="http://svc.test",
        audience="a",
        spec_url="http://svc.test/spec.json",
    )
    spec = await load_policy_spec(pol)
    assert spec is not None
    assert route.call_count == 2
