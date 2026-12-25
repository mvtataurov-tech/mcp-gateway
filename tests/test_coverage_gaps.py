"""Week-7 coverage-gap tests: one test per ``term-missing`` region.

Produced by the week-7 static audit (see CONTRIBUTING.md, "Как достичь 100%
покрытия"). Each class maps to a module/region:

  * TestLoggingConfig          — core/logging.py (was 0% covered)
  * TestObservabilityGaps      — core/observability.py OTLP/lazy/collector branches
  * TestResilienceGaps         — core/resilience.py validators + OPEN w/o timestamp
  * TestSSEGaps                — core/sse.py colon-less lines, id=None extraction
  * TestAggregatorGaps         — malformed tools/list payloads + sanitize reasons
  * TestAuthGaps               — kid-less fallback, unknown kid, bad JWKS docs,
                                 default fetcher, OPTIONS skip
  * TestRouterGaps             — non-dict downstream shaping, subject-token fallback
  * TestMainGaps               — bulkhead handler, chunked payload cap, readyz
  * TestTokenExchangeGaps      — expires_in parsing fallbacks
  * TestRegistryGaps           — ServerRecord passthrough on upsert
  * TestJsonrpcModels          — envelope builders / version validator
"""

from __future__ import annotations

import json
import sys
import types
from typing import Any
from urllib.parse import parse_qsl

import httpx
import jwt as pyjwt
import pytest
import structlog
from fastapi.testclient import TestClient
from pydantic import ValidationError

import core.observability as observability
from core.auth import JwksCache, JWTAuthenticator, _default_jwks_fetcher
from core.config import MCPServerConfig
from core.logging import _add_trace_id, configure_logging, trace_id_ctx_var
from core.resilience import Bulkhead, CircuitBreaker, CircuitState, RetryPolicy
from core.sse import SSEMessageParser, extract_response_message
from main import create_app
from models.jsonrpc import (
    JSONRPCRequest,
    jsonrpc_error,
    jsonrpc_error_response,
    jsonrpc_success_response,
)
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    BulkheadExhaustedError,
    CircuitOpenError,
    DownstreamClient,
)
from services.registry import ServiceRegistry
from services.token_exchange import TokenExchangeService
from tests.conftest import FS_SERVER, GIT_SERVER, make_settings
from tests.test_auth import (
    _SIGNING_KEY,
    ScriptedJwksFetcher,
    auth_settings,
    make_token,
)
from tests.test_auth import build_app as build_auth_app

JWKS_URL = "https://auth.example.com/.well-known/jwks.json"
IDP_TOKEN_URL = "https://idp.example.com/oauth2/token"


def rpc_reply(request: httpx.Request, result: Any) -> httpx.Response:
    request_id = json.loads(request.content)["id"]
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_id, "result": result})


def echo_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}}
    )


def build_gateway(handler, **settings_overrides):
    """App + mock-transport client (auth off by default via conftest)."""
    settings = make_settings(**settings_overrides)
    app = create_app(settings)
    client = DownstreamClient(settings, transport=httpx.MockTransport(handler))
    tc = TestClient(app)
    tc.__enter__()
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    return tc, client


# --------------------------------------------------------------------------- #
# core/logging.py — was 0% covered before week 7
# --------------------------------------------------------------------------- #
class TestLoggingConfig:
    def test_trace_id_processor_injects_from_contextvar(self):
        token = trace_id_ctx_var.set("trace-abc")
        try:
            event = _add_trace_id(None, "info", {"event": "hello"})
        finally:
            trace_id_ctx_var.reset(token)
        assert event["trace_id"] == "trace-abc"

    def test_trace_id_processor_prefers_explicit_and_tolerates_none(self):
        # explicit value wins over the contextvar
        token = trace_id_ctx_var.set("trace-from-ctx")
        try:
            preset = _add_trace_id(None, "info", {"event": "e", "trace_id": "preset"})
            assert preset["trace_id"] == "preset"
        finally:
            trace_id_ctx_var.reset(token)
        # no contextvar set → key simply absent
        bare = _add_trace_id(None, "info", {"event": "e"})
        assert "trace_id" not in bare or bare["trace_id"] is None

    def test_configure_logging_end_to_end_with_unknown_level(self):
        configure_logging("not-a-real-level")  # getattr fallback → INFO, must not raise
        log = structlog.get_logger("gap.logging")
        token = trace_id_ctx_var.set("trace-e2e")
        try:
            log.warning("gap.e2e_event", key="value")  # full processor chain on stdout
        finally:
            trace_id_ctx_var.reset(token)


# --------------------------------------------------------------------------- #
# core/observability.py — OTLP wiring, lazy tracer, CB collector branches
# --------------------------------------------------------------------------- #
class TestObservabilityGaps:
    @staticmethod
    def _stub_otlp_modules(monkeypatch, *, missing: bool = False) -> None:
        """Fake the optional exporter package chain in ``sys.modules``.

        ``missing=True`` plants ``None`` so the import halts with ImportError;
        otherwise a stub module exposing a minimal exporter class is planted.
        """
        parents = [
            "opentelemetry.exporter",
            "opentelemetry.exporter.otlp",
            "opentelemetry.exporter.otlp.proto",
            "opentelemetry.exporter.otlp.proto.http",
        ]
        for name in parents:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        leaf_name = "opentelemetry.exporter.otlp.proto.http.trace_exporter"
        if missing:
            monkeypatch.setitem(sys.modules, leaf_name, None)  # import → ImportError
            return
        leaf = types.ModuleType(leaf_name)

        class _FakeExporter:
            def export(self, spans: Any) -> Any:
                return ()

            def force_flush(self, timeout_millis: int = 0) -> bool:
                return True

            def shutdown(self) -> None:
                return None

        leaf.OTLPSpanExporter = _FakeExporter
        monkeypatch.setitem(sys.modules, leaf_name, leaf)

    def test_otlp_exporter_wired_when_endpoint_configured(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318")
        self._stub_otlp_modules(monkeypatch)
        tracer = observability.setup_telemetry("svc-under-test", "9.9.9")
        assert tracer is not None

    def test_otlp_import_error_is_soft(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318")
        self._stub_otlp_modules(monkeypatch, missing=True)
        tracer = observability.setup_telemetry("svc-under-test", "9.9.9")  # warning, not a crash
        assert tracer is not None

    def test_get_tracer_lazy_initialization(self, monkeypatch):
        monkeypatch.setattr(observability, "_tracer", None)
        assert observability.get_tracer() is not None

    def test_current_traceparent_empty_without_active_span(self):
        carrier = observability.current_traceparent()
        assert isinstance(carrier, dict)
        assert "traceparent" not in carrier  # root context → empty carrier

    def test_cb_collector_without_source_yields_nothing(self, monkeypatch):
        monkeypatch.setattr(observability, "_cb_source", None)
        collector = observability._CircuitBreakerCollector()  # noqa: SLF001 — white-box by design
        assert list(collector.collect()) == []

    def test_register_circuit_breaker_source_is_idempotent(self):
        observability.register_circuit_breaker_source(lambda: {"fs": "closed"})
        observability.register_circuit_breaker_source(
            lambda: {"fs": "open"}
        )  # second call: no re-register
        assert observability._cb_source is not None
        assert observability._cb_source() == {"fs": "open"}


# --------------------------------------------------------------------------- #
# core/resilience.py — constructor validators + defensive state branch
# --------------------------------------------------------------------------- #
class TestResilienceGaps:
    def test_circuit_breaker_rejects_bad_threshold(self):
        with pytest.raises(ValueError, match="failure_threshold"):
            CircuitBreaker(failure_threshold=0)

    def test_retry_policy_rejects_bad_attempts(self):
        with pytest.raises(ValueError, match="max_attempts"):
            RetryPolicy(max_attempts=0)

    def test_bulkhead_rejects_bad_concurrency(self):
        with pytest.raises(ValueError, match="max_concurrency"):
            Bulkhead(max_concurrency=0)

    def test_open_state_without_timestamp_is_tolerated(self):
        cb = CircuitBreaker()
        cb._state = CircuitState.OPEN  # noqa: SLF001 — white-box: defensive branch
        cb._opened_at = None
        assert cb.state is CircuitState.OPEN
        assert not cb.allow_request()


# --------------------------------------------------------------------------- #
# core/sse.py — edge lines and id-less extraction
# --------------------------------------------------------------------------- #
class TestSSEGaps:
    def test_line_without_colon_is_ignored(self):
        parser = SSEMessageParser()
        assert parser.feed("garbage-no-colon") == []
        assert parser.feed("") == []  # nothing was buffered as data

    def test_extract_with_none_request_id_returns_first_response(self):
        messages = [{"id": "a", "result": {}}, {"id": "b", "error": {}}]
        assert extract_response_message(messages) is messages[0]


# --------------------------------------------------------------------------- #
# services/aggregator.py — malformed payloads + sanitize reasons
# --------------------------------------------------------------------------- #
def make_agg(handler, servers=(FS_SERVER, GIT_SERVER), **settings_overrides):
    settings = make_settings(mcp_servers=list(servers), **settings_overrides)
    registry = ServiceRegistry.from_settings(settings)
    client = DownstreamClient(settings, transport=httpx.MockTransport(handler))
    return ToolsAggregator(registry, client), client


class TestAggregatorGaps:
    async def test_non_dict_payload_treated_as_failure(self):
        aggregator, _ = make_agg(lambda req: httpx.Response(200, json=[1, 2]))
        result = await aggregator.aggregate()
        assert set(result.servers_failed) == {"fs", "git"}
        assert all("invalid JSON-RPC" in reason for reason in result.servers_failed.values())

    async def test_non_dict_result_yields_empty_tool_list(self):
        handler = lambda req: rpc_reply(req, "oops")  # noqa: E731 — tiny fixture-style helper
        aggregator, _ = make_agg(handler)
        result = await aggregator.aggregate()
        assert set(result.servers_failed) == {"fs", "git"}  # a broken list is a failure
        assert result.tools == []

    async def test_non_list_tools_treated_as_failure(self):
        handler = lambda req: rpc_reply(req, {"tools": "nope"})  # noqa: E731
        aggregator, _ = make_agg(handler)
        result = await aggregator.aggregate()
        assert set(result.servers_failed) == {"fs", "git"}

    async def test_junk_tool_entries_filtered_out(self):
        tools = ["junk", {}, {"name": ""}, {"name": "real", "description": "d"}]

        def handler(req: httpx.Request) -> httpx.Response:
            return rpc_reply(req, {"tools": tools})

        aggregator, _ = make_agg(handler)
        result = await aggregator.aggregate()
        # same tool name on both servers → namespaced; junk entries dropped
        assert {t["name"] for t in result.tools} == {"fs_real", "git_real"}
        assert aggregator.route("fs_real") == ("fs", "real")

    def test_sanitize_reason_covers_all_error_kinds(self):
        assert (
            ToolsAggregator._sanitize_reason(  # noqa: SLF001 — static helper, white-box by design
                BulkheadExhaustedError("x", target_server="fs", url="u")
            )
            == "at capacity"
        )
        assert (
            ToolsAggregator._sanitize_reason(CircuitOpenError("x", target_server="fs", url="u"))
            == "temporarily unavailable"
        )
        assert ToolsAggregator._sanitize_reason(ValueError("boom")) == "aggregation error"

    async def test_bulkhead_exhaustion_reports_at_capacity(self):
        tools_by_host = {
            "fs-mcp.internal": [{"name": "read_file"}],
            "git-mcp.internal": [{"name": "search"}],
        }

        def handler(req: httpx.Request) -> httpx.Response:
            return rpc_reply(req, {"tools": tools_by_host[req.url.host]})

        aggregator, client = make_agg(handler, downstream_max_concurrency_per_server=1)
        bulkhead = client.bulkhead("fs")
        await bulkhead.__aenter__()  # hold the only permit → fs sheds locally
        try:
            result = await aggregator.aggregate()
        finally:
            await bulkhead.__aexit__(None, None, None)

        assert result.servers_failed["fs"] == "at capacity"
        assert set(result.servers_ok) == {"git"}


# --------------------------------------------------------------------------- #
# core/auth.py — cache edge branches + default fetcher + OPTIONS skip
# --------------------------------------------------------------------------- #
class TestAuthGaps:
    def _authenticator(self) -> JWTAuthenticator:
        return JWTAuthenticator(
            auth_settings(), JwksCache(JWKS_URL, ttl_s=300.0, fetcher=ScriptedJwksFetcher())
        )

    async def test_token_without_kid_uses_single_key_fallback(self):
        authenticator = self._authenticator()
        import time as _time

        token = pyjwt.encode(
            {
                "iss": "https://auth.example.com",
                "aud": "mcp-gateway",
                "iat": int(_time.time()),
                "exp": int(_time.time()) + 300,
            },
            _SIGNING_KEY,
            algorithm="RS256",  # no kid header at all
        )
        claims = await authenticator.validate(token)
        assert claims["aud"] == "mcp-gateway"

    async def test_unknown_kid_after_refresh_rejected(self):
        from core.auth import AuthError

        authenticator = self._authenticator()
        with pytest.raises(AuthError, match="unknown signing key"):
            await authenticator.validate(make_token(kid="ghost"))

    async def test_refresh_rejects_malformed_jwks_document(self):
        from core.auth import AuthError

        async def fetcher() -> Any:
            return 42  # not a JWK Set at all

        cache = JwksCache(JWKS_URL, fetcher=fetcher)
        with pytest.raises(AuthError, match="malformed jwks document"):
            await cache.refresh(force=True)

    async def test_refresh_rejects_empty_key_set(self):
        from core.auth import AuthError

        async def fetcher() -> Any:
            return {"keys": []}

        cache = JwksCache(JWKS_URL, fetcher=fetcher)
        with pytest.raises(AuthError, match="empty jwks document"):
            await cache.refresh(force=True)

    @staticmethod
    def _patch_async_client(monkeypatch, payload: Any) -> None:
        class _FakeResponse:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> Any:
                return payload

        class _FakeAsyncClient:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> _FakeAsyncClient:
                return self

            async def __aexit__(self, *args: Any) -> bool:
                return False

            async def get(self, url: str) -> _FakeResponse:
                return _FakeResponse()

        monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    async def test_default_fetcher_rejects_non_dict_document(self, monkeypatch):
        from core.auth import AuthError

        self._patch_async_client(monkeypatch, [1, 2])
        fetch = _default_jwks_fetcher(JWKS_URL)
        with pytest.raises(AuthError, match="not a JSON object"):
            await fetch()

    async def test_default_fetcher_returns_dict_document(self, monkeypatch):
        self._patch_async_client(monkeypatch, {"keys": []})
        fetch = _default_jwks_fetcher(JWKS_URL)
        assert await fetch() == {"keys": []}

    def test_options_request_skips_auth(self):
        tc, _app = build_auth_app()  # auth_enabled=True inside
        resp = tc.options("/mcp")
        assert resp.status_code != 401  # OPTIONS short-circuits the guard (405 from routing)


# --------------------------------------------------------------------------- #
# api/mcp_router.py — non-dict shaping + subject-token header fallback
# --------------------------------------------------------------------------- #
class TestRouterGaps:
    def test_non_dict_downstream_response_is_an_error(self):
        tc, _ = build_gateway(lambda req: httpx.Response(200, json=[1, 2]))
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )
        assert resp.status_code == 200
        assert resp.json()["error"]["code"] == -32000

    def test_subject_token_header_fallback_without_middleware_claims(self):
        """auth_enabled=false + exchange on: the raw header is the subject token.

        The server carries an audience but no scope lists, so the pre-check
        passes with empty claims and validation is delegated to the IdP.
        """
        billing = MCPServerConfig(
            name="billing", url="http://billing-mcp.internal/mcp", audience="api://billing"
        )
        settings = make_settings(
            mcp_servers=[billing], auth_enabled=False, idp_token_url=IDP_TOKEN_URL
        )

        idp_forms: list[dict[str, str]] = []

        def idp_handler(request: httpx.Request) -> httpx.Response:
            idp_forms.append(dict(parse_qsl(request.content.decode())))
            return httpx.Response(200, json={"access_token": "exchanged-1", "expires_in": 60})

        downstream_auths: list[str | None] = []

        def downstream_handler(request: httpx.Request) -> httpx.Response:
            downstream_auths.append(request.headers.get("authorization"))
            body = json.loads(request.content)
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}}
            )

        app = create_app(
            settings,
            token_exchanger=TokenExchangeService(
                settings, transport=httpx.MockTransport(idp_handler)
            ),
        )
        tc = TestClient(app)
        tc.__enter__()
        client = DownstreamClient(settings, transport=httpx.MockTransport(downstream_handler))
        app.state.downstream_client = client
        app.state.aggregator = ToolsAggregator(app.state.registry, client)

        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "x"}},
            headers={"authorization": "Bearer agent-jwt-raw"},
        )

        assert resp.json()["result"] == {"ok": True}
        assert idp_forms[0]["subject_token"] == "agent-jwt-raw"  # header fallback used
        assert downstream_auths[0] == "Bearer exchanged-1"


# --------------------------------------------------------------------------- #
# main.py — bulkhead handler branch, chunked payload cap, readyz pre-lifespan
# --------------------------------------------------------------------------- #
class TestMainGaps:
    async def test_bulkhead_exhausted_maps_to_minus_32000(self):
        tc, client = build_gateway(echo_handler, downstream_max_concurrency_per_server=1)
        bulkhead = client.bulkhead("fs")
        await bulkhead.__aenter__()  # hold the only permit
        try:
            resp = tc.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "x"}},
                headers={"x-mcp-server": "fs"},
            )
        finally:
            await bulkhead.__aexit__(None, None, None)

        body = resp.json()
        assert body["error"]["code"] == -32000
        assert "capacity" in body["error"]["message"].lower()
        assert body["id"] == 9

    def test_streaming_body_over_limit_rejected_while_reading(self):
        # generator content → chunked transfer, no Content-Length header:
        # the fast path is skipped and the streaming hard cap must fire.
        tc, _ = build_gateway(echo_handler, max_payload_bytes=64)

        def body_gen():
            yield b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"blob": "'
            yield b"x" * 100 + b'"}}'

        resp = tc.post("/mcp", content=body_gen(), headers={"content-type": "application/json"})

        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == -32600

    def test_readyz_reports_client_not_ready_before_lifespan(self):
        app = create_app(make_settings())
        tc = TestClient(app)  # deliberately NOT entered → lifespan never ran
        resp = tc.get("/readyz")
        assert resp.status_code == 503
        assert "client_not_ready" in resp.json()["reasons"]


# --------------------------------------------------------------------------- #
# services/token_exchange.py — expires_in parsing fallbacks
# --------------------------------------------------------------------------- #
class TestTokenExchangeGaps:
    @pytest.mark.parametrize(
        "body",
        [
            {"access_token": "tok"},  # expires_in missing entirely
            {"access_token": "tok", "expires_in": "abc"},  # garbage type
            {"access_token": "tok", "expires_in": None},
        ],
    )
    async def test_ttl_falls_back_to_configured_cap(self, body):
        settings = make_settings(idp_token_url=IDP_TOKEN_URL)
        service = TokenExchangeService(
            settings, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body))
        )
        assert await service.exchange("subject", "api://billing", []) == "tok"


# --------------------------------------------------------------------------- #
# services/registry.py — ServerRecord passthrough on upsert
# --------------------------------------------------------------------------- #
class TestRegistryGaps:
    async def test_upsert_accepts_server_record_passthrough(self):
        registry = ServiceRegistry([FS_SERVER])
        registry.mark_success("fs", ["read_file"])
        record = registry.get("fs")  # already a ServerRecord
        await registry.upsert(record)  # _to_record passthrough branch
        assert registry.get("fs") is record
        assert registry.get("fs").tools == ["read_file"]


# --------------------------------------------------------------------------- #
# models/jsonrpc.py — builders and version validator
# --------------------------------------------------------------------------- #
class TestJsonrpcModels:
    def test_error_object_with_data(self):
        error = jsonrpc_error(-32600, "Invalid Request", data={"hint": "x"})
        assert error == {"code": -32600, "message": "Invalid Request", "data": {"hint": "x"}}

    def test_envelope_builders(self):
        assert jsonrpc_error_response(1, -32001, "Unauthorized") == {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32001, "message": "Unauthorized"},
        }
        assert jsonrpc_success_response("abc", {"ok": True}) == {
            "jsonrpc": "2.0",
            "id": "abc",
            "result": {"ok": True},
        }

    def test_wrong_jsonrpc_version_rejected(self):
        with pytest.raises(ValidationError):
            JSONRPCRequest.model_validate({"jsonrpc": "1.0", "method": "ping"})
