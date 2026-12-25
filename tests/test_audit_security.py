"""Audit items about authorization, limits, secrets and startup safety."""

from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient

from core.config import MCPServerConfig
from core.logging import redact_url
from core.sessions import principal_of
from main import create_app
from services.token_exchange import TokenExchangeService
from tests.conftest import FS_SERVER, make_settings
from tests.gateway_helpers import Gateway, reply, rpc, tools_reply
from tests.test_auth import ScriptedJwksFetcher, auth_settings, bearer, make_token

IDP = "http://idp.internal/token"
BILLING = MCPServerConfig(
    name="billing",
    url="http://billing-mcp.internal/mcp",
    audience="api://billing",
    scopesRead=["billing.read"],
    scopesWrite=["billing.write"],
)
PLAIN = MCPServerConfig(
    name="plain", url="http://plain-mcp.internal/mcp", scopes_read=["plain.read"]
)


def downstream(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if body["method"] == "tools/list":
        return tools_reply(request, "do")
    return reply(request, {"auth": request.headers.get("authorization")})


class Idp:
    def __init__(self, *, expires_in: object = 3600, status: int = 200) -> None:
        self.forms: list[dict[str, str]] = []
        self.expires_in, self.status = expires_in, status

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode()))
        self.forms.append(form)
        await asyncio.sleep(0.01)
        if self.status != 200:
            return httpx.Response(self.status)
        token = f"downstream-{len(self.forms)}"
        return httpx.Response(200, json={"access_token": token, "expires_in": self.expires_in})


def exchanger(idp: Idp, now: list[float] | None = None, **overrides) -> TokenExchangeService:
    settings = make_settings(idp_token_url=IDP, **overrides)
    clock = now or [0.0]
    return TokenExchangeService(
        settings, transport=httpx.MockTransport(idp), time_func=lambda: clock[0]
    )


def protected_gateway(idp: Idp, **overrides) -> Gateway:
    settings = dict(
        auth_enabled=True,
        jwt_issuer=auth_settings().jwt_issuer,
        jwt_audience=auth_settings().jwt_audience,
        idp_token_url=IDP,
        mcp_servers=[BILLING, PLAIN],
    )
    settings.update(overrides)
    return Gateway(
        downstream,
        app_kwargs={
            "jwks_fetcher": ScriptedJwksFetcher(),
            "token_exchanger": exchanger(idp),
        },
        **settings,
    )


def test_tools_list_uses_the_service_identity_and_filters_by_scope():
    idp = Idp()
    gateway = protected_gateway(idp)

    def names(scope: str) -> list[str]:
        response = gateway.post(rpc("tools/list"), **bearer(make_token(scope=scope)))
        return [t["name"] for t in response.json()["result"]["tools"]]

    assert names("billing.read plain.read") == ["billing_do", "plain_do"]
    assert names("plain.read") == ["plain_do"]
    assert names("") == []
    assert idp.forms[0]["grant_type"] == "client_credentials"
    assert "subject_token" not in idp.forms[0]


@pytest.mark.parametrize("server", ["billing", "plain"])
def test_scopes_apply_with_and_without_token_exchange(server):
    gateway = protected_gateway(Idp())
    call = rpc("resources/list")
    nobody = bearer(make_token(scope="other"))

    response = gateway.post(call, x_mcp_server=server, **nobody)

    assert response.json()["error"]["code"] == -32001


def test_rate_limit_is_per_caller_and_server():
    gateway = protected_gateway(Idp(), rate_limit_requests=2, rate_limit_window_s=60)
    alice = bearer(make_token(scope="plain.read", sub="alice"))
    bob = bearer(make_token(scope="plain.read", sub="bob"))

    def status(who: dict[str, str]) -> int:
        return gateway.post(rpc("resources/list"), x_mcp_server="plain", **who).status_code

    assert [status(alice), status(alice), status(alice), status(bob)] == [200, 200, 429, 200]
    limited = gateway.post(rpc("resources/list"), x_mcp_server="plain", **alice)
    assert limited.headers["retry-after"] == "60" and limited.json()["error"]["code"] == -32029
    note = {"jsonrpc": "2.0", "method": "notifications/x"}
    assert gateway.post(note, x_mcp_server="plain", **alice).status_code == 429
    listing = [gateway.post(rpc("tools/list"), **alice).status_code for _ in range(3)]
    assert listing == [200, 200, 429]


def test_rate_limit_for_anonymous_callers():
    gateway = Gateway(downstream, rate_limit_requests=1)

    codes = [gateway.post(rpc("resources/list"), x_mcp_server="fs").status_code for _ in range(2)]

    assert codes == [200, 429]
    assert principal_of({}, None) is None


# ------------------------------------------------------------ token cache --
async def test_concurrent_exchanges_make_one_idp_request():
    idp = Idp()
    service = exchanger(idp)

    tokens = await asyncio.gather(*(service.exchange("subject", "aud", ["a"]) for _ in range(50)))

    assert len(set(tokens)) == 1 and len(idp.forms) == 1
    assert service._locks == {}


async def test_token_cache_is_bounded_and_expires():
    idp, now = Idp(expires_in=100), [0.0]
    service = exchanger(idp, now, te_cache_max_entries=3)
    for i in range(10):
        await service.exchange(f"subject-{i}", "aud", [])
    assert len(service._cache) == 3

    now[0] = 1000.0
    await service.exchange("late", "aud", [])
    await service.exchange("later", "aud", [])
    await service.exchange("latest", "aud", [])
    await service.exchange("one-more", "aud", [])
    assert len(service._cache) == 3


async def test_cached_token_never_outlives_the_subject_token():
    idp, now = Idp(), [0.0]
    service = exchanger(idp, now)
    subject = make_token(exp=int(time.time()) - 10)

    await service.exchange(subject, "aud", [])
    await service.exchange(subject, "aud", [])

    assert len(idp.forms) == 2


@pytest.mark.parametrize("expires_in", [None, "soon"])
async def test_missing_or_odd_expires_in_uses_the_cap(expires_in):
    idp = Idp(expires_in=expires_in)
    service = exchanger(idp)

    await service.exchange("s", "aud", [])
    await service.exchange("s", "aud", [])

    assert len(idp.forms) == 1


def test_idp_outage_marks_only_protected_servers_degraded():
    gateway = protected_gateway(Idp(status=500))

    response = gateway.post(
        rpc("tools/list"), **bearer(make_token(scope="billing.read plain.read"))
    )

    result = response.json()["result"]
    assert [t["name"] for t in result["tools"]] == ["plain_do"]
    assert result["_gateway_meta"]["degraded_servers"] == {"billing": "authorization failed"}
    assert gateway.client.get("/readyz").status_code == 200


def test_readyz_is_503_when_the_only_server_cannot_be_authorized():
    gateway = protected_gateway(Idp(status=500), mcp_servers=[BILLING])

    assert gateway.client.get("/readyz").status_code == 503


# ------------------------------------------------------------------- admin --
def test_admin_endpoint_requires_the_exact_token():
    gateway = Gateway(downstream, admin_token="t0ken")
    post = gateway.client.post

    assert post("/admin/invalidate-cache").status_code == 401
    wrong = post("/admin/invalidate-cache", headers={"x-admin-token": b"t\xf6ken"})
    assert wrong.status_code == 401
    ok = post("/admin/invalidate-cache", headers={"x-admin-token": "t0ken"})
    assert ok.json()["status"] == "invalidated"


def test_unknown_paths_share_one_metric_label():
    gateway = Gateway(downstream)
    for i in range(3):
        gateway.client.get(f"/scan-{i}")

    metrics = gateway.client.get("/metrics").text

    assert 'path="unmatched"' in metrics and "scan-" not in metrics


@pytest.mark.parametrize("supplied", ["x" * 500, "bad id", "<script>"])
def test_hostile_trace_ids_are_replaced(supplied):
    response = Gateway(downstream).post(rpc("ping"), x_mcp_server="fs", x_trace_id=supplied)

    assert response.headers["x-trace-id"] != supplied


def test_traceparent_reaches_downstream_by_default():
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("traceparent"))
        return downstream(request)

    settings = make_settings(mcp_servers=[FS_SERVER])
    with TestClient(create_app(settings)) as client:
        app = client.app
        app.state.downstream_client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        client.post("/mcp", json=rpc("ping"))

    assert seen[-1] and seen[-1].startswith("00-")


# ------------------------------------------------------------------ startup --
@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"jwt_issuer": ""}, "jwt_issuer"),
        ({"jwt_audience": ""}, "jwt_audience"),
        ({"jwks_url": ""}, "jwks_url"),
        ({"jwt_algorithms": ["HS256"]}, "asymmetric"),
        ({"jwt_algorithms": []}, "asymmetric"),
        ({"mcp_servers": [BILLING]}, "audience"),
        ({"mcp_servers": [BILLING], "jwt_audience": "api://billing"}, "must differ"),
    ],
)
def test_unsafe_configuration_stops_the_start(overrides, problem):
    values = {
        "auth_enabled": True,
        "jwt_issuer": "https://idp",
        "jwt_audience": "gw",
        "jwks_url": "http://127.0.0.1:1/jwks",
    }
    values.update(overrides)

    with pytest.raises(RuntimeError, match=problem):
        with TestClient(create_app(make_settings(**values))):
            pass


# ------------------------------------------------------------------ secrets --
@pytest.mark.parametrize(
    "url",
    [
        "redis://:hunter2@redis:6379/0",
        "rediss://user:hunter2@redis/0",
        "redis://redis/0?password=hunter2",
    ],
)
def test_redacted_urls_hide_the_password(url):
    assert "hunter2" not in redact_url(url)


def test_unparseable_url_is_not_echoed():
    assert redact_url("redis://[hunter2") == "<unparseable url>"
