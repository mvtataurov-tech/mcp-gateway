"""Week-6 tests: RFC 8693 token exchange, scope policy and negative auth scenarios.

Coverage matrix (docs/SECURITY.md §5):
  * unit       — scope-policy helpers + TokenExchangeService against a mock IdP;
  * middleware — expired JWT / bad signature / missing bearer → strict -32001;
  * flow       — exchanged token reaches mcp-server, read/write scope selection,
                 agent missing scope (rejected before IdP), IdP denial, and the
                 no-subject-token (-32600) path; log/response leakage checks.
"""

from __future__ import annotations

import json as _json
import time
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from core.config import MCPServerConfig
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from services.token_exchange import (
    GRANT_TYPE_TOKEN_EXCHANGE,
    SUBJECT_TOKEN_TYPE_ACCESS_TOKEN,
    TokenExchangeError,
    TokenExchangeService,
    agent_granted_scopes,
    effective_http_method,
    missing_required_scopes,
    scopes_for_method,
)
from tests.conftest import make_settings
from tests.test_auth import (
    _OTHER_KEY,
    FakeClock,
    ScriptedJwksFetcher,
    bearer,
    make_token,
)

ISSUER = "https://auth.example.com"
GATEWAY_AUDIENCE = "mcp-gateway"
JWKS_URL = "https://auth.example.com/.well-known/jwks.json"
IDP_TOKEN_URL = "https://idp.example.com/oauth2/token"
GW_CLIENT_SECRET = "gw-client-secret"

BILLING = MCPServerConfig(
    name="billing",
    url="http://billing-mcp.internal/mcp",
    audience="api://billing",
    scopes_read=["billing.read"],
    scopes_write=["billing.write"],
)


def exchange_settings(**overrides: Any):
    kwargs: dict[str, Any] = {
        "mcp_servers": [BILLING],
        "auth_enabled": True,
        "jwt_issuer": ISSUER,
        "jwt_audience": GATEWAY_AUDIENCE,
        "jwks_url": JWKS_URL,
        "token_exchange_enabled": True,
        "idp_token_url": IDP_TOKEN_URL,
        "te_client_id": "mcp-gateway",
        "te_client_secret": GW_CLIENT_SECRET,
    }
    kwargs.update(overrides)
    return make_settings(**kwargs)


# --------------------------------------------------------------------------- #
# Mocks
# --------------------------------------------------------------------------- #
class FakeIdp:
    """Mock IdP token endpoint; records every exchange request it receives."""

    def __init__(self, *, status: int = 200, body: dict[str, Any] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = (
            body
            if body is not None
            else {
                "access_token": "exchanged-token-1",
                "token_type": "Bearer",
                "expires_in": 3600,
            }
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status >= 400:
            # deliberately leaky error body — the gateway must never echo it back
            return httpx.Response(
                self.status,
                json={"error": "invalid_grant", "error_description": "subject token expired"},
            )
        return httpx.Response(self.status, json=self.body)

    @property
    def last_form(self) -> dict[str, str]:
        return dict(parse_qsl(self.requests[-1].content.decode()))


class DownstreamRecorder:
    """Mock mcp-server; records requests so tests can assert the bearer used."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = _json.loads(request.content)
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}}
        )

    @property
    def last_authorization(self) -> str | None:
        return self.requests[-1].headers.get("authorization") if self.requests else None


def build_exchange_app(idp: FakeIdp | None = None, **settings_overrides: Any):
    """Full app: scripted JWKS + mock IdP transport + recording downstream."""
    settings = exchange_settings(**settings_overrides)
    idp = idp or FakeIdp()
    recorder = DownstreamRecorder()

    app = create_app(
        settings,
        jwks_fetcher=ScriptedJwksFetcher(),
        token_exchanger=TokenExchangeService(settings, transport=idp.transport),
    )
    tc = TestClient(app)
    tc.__enter__()  # lifespan: warms the JWKS cache via the scripted fetcher
    downstream = DownstreamClient(settings, transport=httpx.MockTransport(recorder.handler))
    app.state.downstream_client = downstream
    app.state.aggregator = ToolsAggregator(app.state.registry, downstream)
    return tc, idp, recorder


def call_payload(name: str = "get_invoice") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }


def billing_headers(token: str | None) -> dict[str, str]:
    headers = {"x-mcp-server": "billing"}
    if token is not None:
        headers.update(bearer(token))
    return headers


def make_service(
    idp: FakeIdp | None = None, **overrides: Any
) -> tuple[TokenExchangeService, FakeIdp]:
    settings = exchange_settings(**overrides)
    idp = idp or FakeIdp()
    return TokenExchangeService(settings, transport=idp.transport), idp


# --------------------------------------------------------------------------- #
# Scope policy — unit
# --------------------------------------------------------------------------- #
class TestScopePolicy:
    def test_get_and_head_map_to_read_scopes(self):
        assert scopes_for_method("GET", ["billing.read"], ["billing.write"]) == ["billing.read"]
        assert scopes_for_method("HEAD", ["billing.read"], ["billing.write"]) == ["billing.read"]
        assert scopes_for_method("get", ["billing.read"], ["billing.write"]) == [
            "billing.read"
        ]  # case-insensitive

    def test_other_methods_map_to_write_scopes(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert scopes_for_method(method, ["billing.read"], ["billing.write"]) == [
                "billing.write"
            ]

    def test_effective_http_method_mapping(self):
        assert effective_http_method("tools/list") == "GET"
        assert effective_http_method("resources/list") == "GET"
        assert effective_http_method("prompts/list") == "GET"
        assert effective_http_method("ping") == "GET"
        # write default for calls and anything unannotated
        assert effective_http_method("tools/call") == "POST"
        assert effective_http_method("resources/read") == "POST"
        assert effective_http_method("custom/method") == "POST"

    def test_agent_granted_scopes_parsing(self):
        assert agent_granted_scopes({"scope": "billing.read billing.write"}) == {
            "billing.read",
            "billing.write",
        }
        assert agent_granted_scopes({"scp": ["crm.read", "crm.write"]}) == {"crm.read", "crm.write"}
        assert agent_granted_scopes({}) == set()
        assert agent_granted_scopes({"scope": 42}) == set()  # garbage claim type

    def test_missing_required_scopes(self):
        claims = {"scope": "billing.read"}
        assert missing_required_scopes(claims, ["billing.read"]) == []
        assert missing_required_scopes(claims, ["billing.read", "billing.write"]) == [
            "billing.write"
        ]
        assert missing_required_scopes({}, ["billing.write"]) == ["billing.write"]


# --------------------------------------------------------------------------- #
# TokenExchangeService — unit (mock IdP transport)
# --------------------------------------------------------------------------- #
class TestTokenExchangeService:
    async def test_posts_rfc8693_form_fields(self):
        service, idp = make_service()
        token = await service.exchange("agent-jwt-1", "api://billing", ["billing.write"])

        assert token == "exchanged-token-1"
        form = idp.last_form
        assert form["grant_type"] == GRANT_TYPE_TOKEN_EXCHANGE
        assert form["subject_token"] == "agent-jwt-1"
        assert form["subject_token_type"] == SUBJECT_TOKEN_TYPE_ACCESS_TOKEN
        assert form["audience"] == "api://billing"
        assert form["scope"] == "billing.write"
        assert form["client_id"] == "mcp-gateway"
        assert form["client_secret"] == GW_CLIENT_SECRET

    async def test_result_cached_until_ttl_expires(self):
        clock = FakeClock()
        settings = exchange_settings()
        idp = FakeIdp()
        service = TokenExchangeService(settings, transport=idp.transport, time_func=clock)

        await service.exchange("agent-jwt-1", "api://billing", ["billing.write"])
        await service.exchange("agent-jwt-1", "api://billing", ["billing.write"])  # cache hit
        assert len(idp.requests) == 1

        clock.advance(61.0)  # te_cache_ttl_s default = 60 → entry expired
        await service.exchange("agent-jwt-1", "api://billing", ["billing.write"])
        assert len(idp.requests) == 2

    async def test_cache_isolated_per_audience_and_scopes(self):
        service, idp = make_service()
        await service.exchange("agent-jwt-1", "api://billing", ["billing.read"])
        await service.exchange("agent-jwt-1", "api://crm", ["crm.read"])  # different audience
        await service.exchange(
            "agent-jwt-1", "api://billing", ["billing.write"]
        )  # different scopes
        assert len(idp.requests) == 3

    async def test_idp_client_error_raises_sanitized_error(self):
        service, _ = make_service(FakeIdp(status=400))
        with pytest.raises(TokenExchangeError) as exc_info:
            await service.exchange("agent-jwt-1", "api://billing", ["billing.write"])
        # reason is log-only; the IdP's error_description must not leak into it
        assert exc_info.value.reason.startswith("idp rejected exchange")
        assert "expired" not in exc_info.value.reason

    async def test_idp_server_error_raises(self):
        service, _ = make_service(FakeIdp(status=503))
        with pytest.raises(TokenExchangeError) as exc_info:
            await service.exchange("agent-jwt-1", "api://billing", [])
        assert "http=503" in exc_info.value.reason

    async def test_network_failure_maps_to_error(self):
        def _refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        settings = exchange_settings()
        service = TokenExchangeService(settings, transport=httpx.MockTransport(_refuse))
        with pytest.raises(TokenExchangeError) as exc_info:
            await service.exchange("agent-jwt-1", "api://billing", [])
        assert "idp unreachable" in exc_info.value.reason

    async def test_missing_access_token_in_response(self):
        settings = exchange_settings()
        service = TokenExchangeService(
            settings,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"token_type": "Bearer"})
            ),
        )
        with pytest.raises(TokenExchangeError) as exc_info:
            await service.exchange("agent-jwt-1", "api://billing", [])
        assert exc_info.value.reason == "missing access_token in idp response"

    async def test_non_json_body_maps_to_error(self):
        settings = exchange_settings()
        service = TokenExchangeService(
            settings,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="not-json")),
        )
        with pytest.raises(TokenExchangeError) as exc_info:
            await service.exchange("agent-jwt-1", "api://billing", [])
        assert exc_info.value.reason == "malformed idp response"

    async def test_cache_ttl_capped_by_expires_in_minus_skew(self):
        clock = FakeClock()
        settings = exchange_settings(te_cache_ttl_s=3600)
        idp = FakeIdp(body={"access_token": "tok", "expires_in": 100})
        service = TokenExchangeService(settings, transport=idp.transport, time_func=clock)

        await service.exchange("agent-jwt-1", "api://billing", [])
        clock.advance(69.0)  # ttl = min(3600, 100 - 30) = 70 → still fresh
        await service.exchange("agent-jwt-1", "api://billing", [])
        assert len(idp.requests) == 1

        clock.advance(2.0)
        await service.exchange("agent-jwt-1", "api://billing", [])
        assert len(idp.requests) == 2

    def test_configured_flag(self):
        enabled, _ = make_service()
        assert enabled.configured is True
        disabled, _ = make_service(token_exchange_enabled=False)
        assert disabled.configured is False
        no_url, _ = make_service(idp_token_url="")
        assert no_url.configured is False


# --------------------------------------------------------------------------- #
# Negative auth scenarios — middleware level (strict JSON-RPC -32001)
# --------------------------------------------------------------------------- #
class TestNegativeAuthScenarios:
    def _assert_strict_unauthorized(self, resp):
        assert resp.status_code == 401
        assert resp.headers.get("www-authenticate") == "Bearer"
        assert resp.json() == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32001, "message": "Unauthorized"},
        }

    def test_expired_jwt_returns_strict_jsonrpc_error(self):
        tc, _idp, recorder = build_exchange_app()
        expired = make_token(scope="billing.write", exp=int(time.time()) - 10)

        resp = tc.post("/mcp", json=call_payload(), headers=billing_headers(expired))

        self._assert_strict_unauthorized(resp)
        assert recorder.requests == []  # never reached mcp-server

    def test_bad_signature_returns_strict_jsonrpc_error(self):
        tc, _idp, recorder = build_exchange_app()
        # signed by a different key but claiming kid=key-1 (JWKS holds the other public key)
        forged = make_token(key=_OTHER_KEY, scope="billing.write")

        resp = tc.post("/mcp", json=call_payload(), headers=billing_headers(forged))

        self._assert_strict_unauthorized(resp)
        assert recorder.requests == []

    def test_missing_bearer_header_returns_strict_jsonrpc_error(self):
        tc, _idp, _recorder = build_exchange_app()

        resp = tc.post("/mcp", json=call_payload(), headers={"x-mcp-server": "billing"})

        self._assert_strict_unauthorized(resp)


# --------------------------------------------------------------------------- #
# Token exchange flow — integration
# --------------------------------------------------------------------------- #
class TestTokenExchangeFlow:
    def test_tools_call_exchanges_write_scopes_and_forwards(self):
        tc, idp, recorder = build_exchange_app()
        agent = make_token(scope="billing.read billing.write")

        resp = tc.post("/mcp", json=call_payload(), headers=billing_headers(agent))

        assert resp.status_code == 200
        assert resp.json()["result"] == {"ok": True}

        form = idp.last_form
        assert form["grant_type"] == GRANT_TYPE_TOKEN_EXCHANGE
        assert form["subject_token"] == agent
        assert form["audience"] == "api://billing"
        assert form["scope"] == "billing.write"  # tools/call → write policy

        # the exchanged token — not the agent JWT — reached mcp-server
        assert recorder.last_authorization == "Bearer exchanged-token-1"

    def test_read_method_requests_read_scopes(self):
        tc, idp, recorder = build_exchange_app()
        agent = make_token(scope="billing.read")

        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 8, "method": "ping"},
            headers=billing_headers(agent),
        )

        assert resp.status_code == 200
        assert idp.last_form["scope"] == "billing.read"  # ping → GET-equivalent
        assert recorder.last_authorization == "Bearer exchanged-token-1"

    def test_exchanged_token_is_cached_across_calls(self):
        tc, idp, _recorder = build_exchange_app()
        agent = make_token(scope="billing.write")

        tc.post("/mcp", json=call_payload(), headers=billing_headers(agent))
        tc.post("/mcp", json=call_payload(name="send_invoice"), headers=billing_headers(agent))

        assert len(idp.requests) == 1  # second call served from the hash-keyed cache

    def test_agent_missing_scope_rejected_before_idp(self):
        tc, idp, recorder = build_exchange_app()
        agent = make_token(scope="billing.read")  # no billing.write

        resp = tc.post("/mcp", json=call_payload(), headers=billing_headers(agent))

        assert resp.json()["error"] == {"code": -32001, "message": "Unauthorized"}
        assert idp.requests == []  # pre-check short-circuits the exchange
        assert recorder.requests == []

    def test_idp_denial_maps_to_unauthorized_without_leakage(self):
        tc, _idp, recorder = build_exchange_app(idp=FakeIdp(status=400))
        agent = make_token(scope="billing.read billing.write")

        resp = tc.post("/mcp", json=call_payload(), headers=billing_headers(agent))

        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == 7
        assert body["error"] == {"code": -32001, "message": "Unauthorized"}
        # no IdP details echoed back to the agent
        assert "invalid_grant" not in resp.text
        assert "subject token expired" not in resp.text
        assert recorder.requests == []  # mcp-server never called

    def test_exchange_without_subject_token_is_invalid_request(self):
        # auth disabled (public deployment) but exchange required: no bearer at all
        tc, idp, recorder = build_exchange_app(auth_enabled=False)

        resp = tc.post("/mcp", json=call_payload(), headers={"x-mcp-server": "billing"})

        assert resp.json()["error"]["code"] == -32600
        assert "Subject token required" in resp.json()["error"]["message"]
        assert idp.requests == []
        assert recorder.requests == []

    def test_no_detail_leakage_in_logs(self):
        with capture_logs() as logs:
            tc, _idp, _recorder = build_exchange_app(idp=FakeIdp(status=400))
            agent = make_token(scope="billing.read billing.write")

            # N1: expired JWT rejected by the middleware ...
            expired = make_token(exp=int(time.time()) - 10)
            tc.post("/mcp", json=call_payload(), headers=billing_headers(expired))
            # ... and N5: IdP denial during exchange
            tc.post("/mcp", json=call_payload(), headers=billing_headers(agent))

            needles = [agent, expired, "subject token expired", "invalid_grant", GW_CLIENT_SECRET]
            for entry in logs:
                rendered = _json.dumps(entry, default=str)
                for needle in needles:
                    assert (
                        needle not in rendered
                    ), f"leaked {needle!r} in log event {entry.get('event')}"
