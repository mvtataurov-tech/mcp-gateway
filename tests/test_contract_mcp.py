"""Week-5 contract tests: mcp-gateway ↔ mcp-server (Streamable HTTP).

The mock in ``tests/mock_mcp_server.py`` mirrors the wire format of
mvtataurov-tech/mcp-server (FastMCP streamable-http, stateless): JSON-RPC 2.0
envelopes over application/json or text/event-stream, Mcp-Session-Id header,
meta-tools search_operations / describe_operation / invoke_operation.

The gateway is wired to the mock through httpx.ASGITransport — a real ASGI
dialogue with no sockets involved.
"""

from __future__ import annotations

import json as _json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from core.config import MCPServerConfig, Settings
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings
from tests.mock_mcp_server import PROTOCOL_VERSION, MockMCPServer

BILLING_URL = "http://billing-mcp.internal/mcp"
CRM_URL = "http://crm-mcp.internal/mcp"


class DispatchingASGITransport(httpx.AsyncBaseTransport):
    """Routes each downstream request to the mock app selected by URL host."""

    def __init__(self, apps_by_host: dict[str, Any]) -> None:
        self._apps = apps_by_host

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        app = self._apps[request.url.host]
        return await httpx.ASGITransport(app=app).handle_async_request(request)


def build_gateway(
    mocks: dict[str, MockMCPServer],
    server_urls: dict[str, str],
    **settings_overrides: Any,
) -> tuple[TestClient, DownstreamClient]:
    """Gateway wired to mock mcp-servers via ASGI transport (no sockets)."""
    servers = [MCPServerConfig(name=name, url=url) for name, url in server_urls.items()]
    defaults: dict[str, Any] = {"mcp_servers": servers, "auth_enabled": False}
    defaults.update(settings_overrides)
    settings: Settings = make_settings(**defaults)

    apps_by_host = {httpx.URL(url).host: mocks[name].app for name, url in server_urls.items()}
    transport = DispatchingASGITransport(apps_by_host)

    app = create_app(settings)
    client = DownstreamClient(
        settings,
        transport=transport,
        rng=lambda lo, hi: 0.0,  # zero-delay retries keep contract tests fast
    )

    tc = TestClient(app)
    tc.__enter__()  # run lifespan
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    return tc, client


def single_gateway(
    mock: MockMCPServer, **settings_overrides: Any
) -> tuple[TestClient, DownstreamClient]:
    return build_gateway({"billing": mock}, {"billing": BILLING_URL}, **settings_overrides)


def rpc(method: str, req_id: int = 1, params: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


# --------------------------------------------------------------------------- #
# Streamable HTTP wire format (JSON + SSE modes)
# --------------------------------------------------------------------------- #
class TestStreamableHttpContract:
    def test_tools_list_json_mode_parses_tool_schemas(self):
        tc, _ = single_gateway(MockMCPServer())
        resp = tc.post("/mcp", json=rpc("tools/list"))

        assert resp.status_code == 200
        tools = resp.json()["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        assert set(by_name) == {"search_operations", "describe_operation", "invoke_operation"}
        # MCP tool schema shape survives the round trip untouched
        assert by_name["search_operations"]["inputSchema"]["type"] == "object"
        assert by_name["search_operations"]["inputSchema"]["required"] == ["query"]
        assert by_name["invoke_operation"]["description"]

    def test_tools_list_sse_mode_parses_frames(self):
        tc, _ = single_gateway(MockMCPServer(sse_default=True))
        resp = tc.post("/mcp", json=rpc("tools/list"))

        assert resp.status_code == 200
        tools = resp.json()["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "search_operations",
            "describe_operation",
            "invoke_operation",
        }

    def test_initialize_passthrough_protocol_version(self):
        tc, _ = single_gateway(MockMCPServer())
        resp = tc.post(
            "/mcp",
            json=rpc(
                "initialize", params={"protocolVersion": PROTOCOL_VERSION, "capabilities": {}}
            ),
        )

        result = resp.json()["result"]
        assert result["protocolVersion"] == PROTOCOL_VERSION
        assert result["serverInfo"]["name"] == "mock-mcp-server"

    def test_ping_passthrough(self):
        tc, _ = single_gateway(MockMCPServer())
        resp = tc.post("/mcp", json=rpc("ping"))

        assert resp.json()["result"] == {}

    def test_unknown_method_error_envelope_passed_through(self):
        """Server-side JSON-RPC error (-32601) reaches the agent verbatim."""
        tc, _ = single_gateway(MockMCPServer())
        resp = tc.post("/mcp", json=rpc("weird/method"))

        body = resp.json()
        assert body["error"]["code"] == -32601
        assert "Method not found" in body["error"]["message"]

    def test_accept_header_declares_both_media_types(self):
        mock = MockMCPServer()
        tc, _ = single_gateway(mock)
        tc.post("/mcp", json=rpc("ping"))

        accept = mock.calls[0]["headers"]["accept"]
        assert "application/json" in accept and "text/event-stream" in accept


# --------------------------------------------------------------------------- #
# SSE disconnect handling
# --------------------------------------------------------------------------- #
class TestSSEDisconnectHandling:
    def test_truncated_sse_stream_maps_to_minus_32000(self):
        mock = MockMCPServer(sse_default=True)
        mock.disconnect_mid_stream = True  # frame cut mid-way, no terminator
        tc, _ = single_gateway(mock)

        resp = tc.post("/mcp", json=rpc("ping"))

        body = resp.json()
        assert body["error"]["code"] == -32000
        assert "sse" in body["error"]["message"].lower()  # sanitized, no URL leak

    def test_truncated_sse_in_aggregation_degrades_gracefully(self):
        billing = MockMCPServer(sse_default=True)
        billing.disconnect_mid_stream = True
        crm = MockMCPServer()
        tc, _ = build_gateway(
            {"billing": billing, "crm": crm},
            {"billing": BILLING_URL, "crm": CRM_URL},
        )

        resp = tc.post("/mcp", json=rpc("tools/list"))

        result = resp.json()["result"]
        # healthy crm still contributes; broken billing is reported as degraded.
        # Names stay stable while billing is down: prefixes depend on the number
        # of configured servers, not on who answered this time.
        assert {t["name"] for t in result["tools"]} == {
            "crm_search_operations",
            "crm_describe_operation",
            "crm_invoke_operation",
        }
        assert set(result["_gateway_meta"]["degraded_servers"]) == {"billing"}


# --------------------------------------------------------------------------- #
# Session id propagation (X-MCP-Session-Id / Mcp-Session-Id)
# --------------------------------------------------------------------------- #
class TestSessionIdPropagation:
    """Downstream session ids travel through the agent, wrapped by the gateway."""

    @pytest.mark.parametrize("header", ["mcp-session-id", "x-mcp-session-id"])
    def test_session_is_wrapped_and_forwarded_back(self, header):
        mock = MockMCPServer(session_header=header)
        tc, _ = single_gateway(mock)

        first = tc.post("/mcp", json=rpc("initialize"))
        wrapped = first.headers["mcp-session-id"]
        assert wrapped.startswith("gw1.") and "mock-session-1" not in wrapped
        assert "mcp-session-id" not in mock.calls[0]["headers"]

        tc.post("/mcp", json=rpc("ping"), headers={"mcp-session-id": wrapped})
        headers = mock.calls[-1]["headers"]
        assert headers["mcp-session-id"] == "mock-session-1"
        assert headers["x-mcp-session-id"] == "mock-session-1"  # forwarded under both names

    def test_no_session_is_reused_for_a_caller_that_has_none(self):
        mock = MockMCPServer()
        tc, _ = single_gateway(mock)

        tc.post("/mcp", json=rpc("initialize"))
        tc.post("/mcp", json=rpc("ping"))

        assert "mcp-session-id" not in mock.calls[-1]["headers"]

    def test_session_of_one_server_is_not_sent_to_another(self):
        billing = MockMCPServer(session_id="sess-billing")
        crm = MockMCPServer(session_id="sess-crm")
        tc, _ = build_gateway(
            {"billing": billing, "crm": crm},
            {"billing": BILLING_URL, "crm": CRM_URL},
        )
        wrapped = tc.post(
            "/mcp", json=rpc("initialize"), headers={"x-mcp-server": "billing"}
        ).headers["mcp-session-id"]

        tc.post(
            "/mcp", json=rpc("ping"), headers={"x-mcp-server": "crm", "mcp-session-id": wrapped}
        )

        assert "mcp-session-id" not in crm.calls[-1]["headers"]

    def test_forged_session_is_answered_with_404(self):
        mock = MockMCPServer()
        tc, _ = single_gateway(mock)
        mock.calls.clear()

        resp = tc.post("/mcp", json=rpc("ping"), headers={"mcp-session-id": "gw1.YQ.Yg.forged"})

        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == -32002
        assert mock.calls == []


# --------------------------------------------------------------------------- #
# Namespaced routing: billing_invoke_operation → correct base_url + body
# --------------------------------------------------------------------------- #
class TestNamespacedToolRouting:
    def _two_servers(self) -> tuple[TestClient, MockMCPServer, MockMCPServer]:
        billing = MockMCPServer()
        crm = MockMCPServer()
        tc, _ = build_gateway(
            {"billing": billing, "crm": crm},
            {"billing": BILLING_URL, "crm": CRM_URL},
        )
        return tc, billing, crm

    def test_tools_list_namespaces_colliding_tool_names(self):
        tc, _, _ = self._two_servers()
        resp = tc.post("/mcp", json=rpc("tools/list"))

        names = {t["name"] for t in resp.json()["result"]["tools"]}
        assert names == {
            "billing_search_operations",
            "billing_describe_operation",
            "billing_invoke_operation",
            "crm_search_operations",
            "crm_describe_operation",
            "crm_invoke_operation",
        }

    def test_billing_invoke_operation_routes_to_correct_server_and_body(self):
        tc, billing, crm = self._two_servers()

        # 1) aggregation populates the namespace map (all three names collide)
        list_resp = tc.post("/mcp", json=rpc("tools/list"))
        assert "billing_invoke_operation" in {
            t["name"] for t in list_resp.json()["result"]["tools"]
        }

        # 2) tools/call with the namespaced name
        call_resp = tc.post(
            "/mcp",
            json=rpc(
                "tools/call",
                req_id=2,
                params={
                    "name": "billing_invoke_operation",
                    "arguments": {"operation_id": "get_invoice"},
                },
            ),
        )

        assert call_resp.status_code == 200
        # result content is the shaped invoke_operation payload from the mock
        text = call_resp.json()["result"]["content"][0]["text"]
        assert _json.loads(text)["operation_id"] == "get_invoice"

        # forwarded to the billing base_url with the ORIGINAL tool name restored
        assert billing.calls[-1]["method"] == "tools/call"
        forwarded_params = billing.calls[-1]["params"]
        assert forwarded_params["name"] == "invoke_operation"
        assert forwarded_params["arguments"] == {"operation_id": "get_invoice"}
        # crm was not touched by this call
        assert all(c["method"] != "tools/call" for c in crm.calls)

    def test_crm_invoke_operation_routes_to_crm(self):
        tc, billing, crm = self._two_servers()
        tc.post("/mcp", json=rpc("tools/list"))

        resp = tc.post(
            "/mcp",
            json=rpc(
                "tools/call",
                req_id=2,
                params={
                    "name": "crm_invoke_operation",
                    "arguments": {"operation_id": "list_orders"},
                },
            ),
        )

        assert resp.status_code == 200
        assert crm.tool_calls[-1] == {
            "name": "invoke_operation",
            "arguments": {"operation_id": "list_orders"},
        }
        assert billing.tool_calls == []


# --------------------------------------------------------------------------- #
# Failure simulation (latency/error knobs of the mock)
# --------------------------------------------------------------------------- #
class TestFailureSimulation:
    def test_503_server_degrades_tools_list_aggregation(self):
        tc, _ = single_gateway(MockMCPServer(fail_status=503))
        resp = tc.post("/mcp", json=rpc("tools/list"))

        result = resp.json()["result"]
        assert result["tools"] == []  # degraded but not a crash
        meta = result["_gateway_meta"]
        assert set(meta["degraded_servers"]) == {"billing"}
        assert "error" in meta["degraded_servers"]["billing"].lower()

    def test_invoke_operation_end_to_end_content(self):
        mock = MockMCPServer()
        tc, _ = single_gateway(mock)

        resp = tc.post(
            "/mcp",
            json=rpc(
                "tools/call",
                params={"name": "invoke_operation", "arguments": {"operation_id": "get_invoice"}},
            ),
        )

        content_text = resp.json()["result"]["content"][0]["text"]
        payload = _json.loads(content_text)
        assert payload == {
            "operation_id": "get_invoice",
            "status_code": 200,
            "result": {"items": [{"id": "get_invoice-1"}]},
        }
        # single server → no namespacing, original name forwarded
        assert mock.tool_calls[-1]["name"] == "invoke_operation"
