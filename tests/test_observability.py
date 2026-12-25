"""Week-4 tests: OTel traceparent propagation, Prometheus metrics, readiness."""

from __future__ import annotations

import json as _json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from core.observability import current_traceparent
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings
from tests.test_auth import ScriptedJwksFetcher

TRACEPARENT_RE = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f0-9]{2}$")


@pytest.fixture(autouse=True)
def _fresh_tracer_provider():
    # OTel разрешает установить глобальный TracerProvider лишь раз за процесс;
    # сбрасываем guard, чтобы каждый тест получал свой InMemorySpanExporter.
    trace._TRACER_PROVIDER_SET_ONCE._done = False
    yield


def echo_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}}
    )


def build(handler=echo_handler, *, jwks_fetcher=None, **settings_overrides):
    defaults: dict[str, Any] = {"auth_enabled": False}
    defaults.update(settings_overrides)
    settings = make_settings(**defaults)

    exporter = InMemorySpanExporter()
    app = create_app(
        settings,
        jwks_fetcher=jwks_fetcher,
        header_provider=current_traceparent,
        span_processor=SimpleSpanProcessor(exporter),
    )
    mock_client = DownstreamClient(
        settings,
        transport=httpx.MockTransport(handler),
        header_provider=current_traceparent,
    )

    tc = TestClient(app)
    tc.__enter__()
    app.state.downstream_client = mock_client
    app.state.aggregator = ToolsAggregator(app.state.registry, mock_client)
    return tc, mock_client, exporter


class TestTracing:
    def test_traceparent_propagated_to_downstream(self):
        seen_headers: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            return echo_handler(request)

        tc, _, exporter = build(handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )

        assert resp.status_code == 200
        traceparent = seen_headers[0].get("traceparent")
        assert traceparent is not None, "traceparent header must reach the downstream server"
        assert TRACEPARENT_RE.match(traceparent)

        spans = exporter.get_finished_spans()
        assert any(span.name == "mcp.request" for span in spans)

    def test_incoming_trace_id_is_echoed(self):
        tc, _, _ = build()
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs", "x-trace-id": "abc123"},
        )

        assert resp.headers.get("x-trace-id") == "abc123"


class TestMetrics:
    def test_metrics_endpoint_exposes_counters_histogram_and_cb_state(self):
        tc, client, _ = build()
        tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )
        tc.get("/healthz")

        body = tc.get("/metrics").text
        assert "mcp_gateway_requests_total" in body
        assert 'path="/mcp"' in body
        assert "mcp_gateway_request_duration_seconds" in body

        client.breaker("fs")  # materialize the breaker so the gauge has data
        body = tc.get("/metrics").text
        assert "mcp_gateway_circuit_breaker_state" in body
        assert 'server="fs"' in body


class TestReadiness:
    def test_ready_when_jwks_loaded_and_server_reachable(self):
        tc, _, _ = build(
            auth_enabled=True,
            jwt_issuer="https://auth.example.com",
            jwt_audience="mcp-gateway",
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            jwks_fetcher=ScriptedJwksFetcher(),
        )
        resp = tc.get("/readyz")

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert set(body["healthy_servers"]) == {"fs", "git"}

    def test_not_ready_when_all_servers_down(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        tc, _, _ = build(handler)
        resp = tc.get("/readyz")

        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "not_ready"
        assert "no_reachable_server" in body["reasons"]

    def test_not_ready_when_jwks_not_loaded(self):
        async def failing_fetcher() -> dict:
            raise RuntimeError("jwks endpoint down")

        tc, _, _ = build(
            auth_enabled=True,
            jwt_issuer="https://auth.example.com",
            jwt_audience="mcp-gateway",
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            jwks_fetcher=failing_fetcher,
        )
        resp = tc.get("/readyz")

        assert resp.status_code == 503
        assert "jwks_not_loaded" in resp.json()["reasons"]

    def test_not_ready_without_registered_servers(self):
        tc, _, _ = build(mcp_servers=[])
        resp = tc.get("/readyz")

        assert resp.status_code == 503
        assert "no_servers_registered" in resp.json()["reasons"]
