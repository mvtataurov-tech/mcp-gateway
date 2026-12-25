"""Unit tests: POST /mcp routing, error mapping, payload limits,
fan-out tools/list and namespaced tools/call routing."""

from __future__ import annotations

import json as _json

import httpx
from fastapi.testclient import TestClient

from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import DB_SERVER, FS_SERVER, GIT_SERVER, make_settings


def build_test_client(handler, **settings_overrides) -> tuple[TestClient, DownstreamClient]:
    """App under test with a mock-transport downstream client injected."""
    settings = make_settings(**settings_overrides)
    app = create_app(settings)
    mock_client = DownstreamClient(settings, transport=httpx.MockTransport(handler))

    tc = TestClient(app)
    tc.__enter__()  # run lifespan
    app.state.downstream_client = mock_client
    app.state.aggregator = ToolsAggregator(app.state.registry, mock_client)
    return tc, mock_client


def echo_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}}
    )


class TestHappyPath:
    def test_forwards_request_and_returns_result(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"server": "fs"}}
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["result"] == {"echo": "ping"}
        assert body["id"] == 1

    def test_trace_id_header_is_returned(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )

        assert resp.status_code == 200
        assert resp.headers.get("x-trace-id")

    def test_server_selected_by_header(self):
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return echo_handler(request)

        tc, _ = build_test_client(handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "git"},
        )

        assert resp.status_code == 200
        assert seen_urls == ["http://git-mcp.internal/mcp"]

    def test_routing_hint_stripped_before_forwarding(self):
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(_json.loads(request.content))
            return echo_handler(request)

        tc, _ = build_test_client(handler)
        resp = tc.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"server": "fs"}}
        )

        assert resp.status_code == 200
        assert seen_bodies[0]["params"] is None or "server" not in (
            seen_bodies[0].get("params") or {}
        )


class TestUpstreamFailures:
    def test_read_timeout_maps_to_jsonrpc_minus_32000(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        tc, _ = build_test_client(handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "x"}},
            headers={"x-mcp-server": "fs"},
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["error"]["code"] == -32000
        assert body["id"] == 7
        # sanitized: no internal topology leaked to the client
        assert "fs-mcp.internal" not in resp.text

    def test_connect_error_maps_to_jsonrpc_minus_32000(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        tc, _ = build_test_client(handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 8, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )

        body = resp.json()
        assert body["error"]["code"] == -32000
        assert "unreachable" in body["error"]["message"].lower()


class TestRequestValidation:
    def test_invalid_json_returns_parse_error(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post("/mcp", content=b"{not-json", headers={"content-type": "application/json"})

        assert resp.json()["error"]["code"] == -32700

    def test_missing_method_returns_invalid_request(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1})

        assert resp.json()["error"]["code"] == -32600

    def test_unknown_server_returns_minus_32001(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "nope"},
        )

        assert resp.json()["error"]["code"] == -32001

    def test_no_target_server_returns_invalid_request(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "resources/list"})

        assert resp.json()["error"]["code"] == -32600

    def test_batch_rejected(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}])

        assert resp.json()["error"]["code"] == -32600

    def test_payload_too_large_returns_413(self):
        tc, _ = build_test_client(echo_handler, max_payload_bytes=64)
        big_body = (
            b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"blob": "'
            + b"x" * 200
            + b"}}"
        )

        resp = tc.post("/mcp", content=big_body, headers={"content-type": "application/json"})

        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == -32600


class TestAggregatedToolsList:
    def _handler(self, request: httpx.Request) -> httpx.Response:
        body = _json.loads(request.content)
        if request.url.host == "db-mcp.internal":
            return httpx.Response(503, text="down")  # degraded server
        tools_by_host = {
            "fs-mcp.internal": [{"name": "read_file", "description": "Read a file"}],
            "git-mcp.internal": [{"name": "search", "description": "Search repos"}],
        }
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"tools": tools_by_host[request.url.host]},
            },
        )

    def test_tools_list_fans_out_and_degrades_gracefully(self):
        tc, _ = build_test_client(
            self._handler,
            mcp_servers=[FS_SERVER, GIT_SERVER, DB_SERVER],
        )
        resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

        assert resp.status_code == 200
        result = resp.json()["result"]
        # merged tools from the two healthy servers despite db being down
        assert {t["name"] for t in result["tools"]} == {"fs_read_file", "git_search"}
        meta = result["_gateway_meta"]
        assert set(meta["servers_ok"]) == {"fs", "git"}
        assert set(meta["degraded_servers"]) == {"db"}

    def test_tools_call_routed_via_namespace_map(self):
        seen: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = _json.loads(request.content)
            seen.append((request.url.host, body))
            if body["method"] == "tools/list":
                tools_by_host = {
                    "fs-mcp.internal": [{"name": "search", "description": "fs search"}],
                    "git-mcp.internal": [
                        {"name": "search", "description": "git search"},
                        {"name": "commit"},
                    ],
                }
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {"tools": tools_by_host[request.url.host]},
                    },
                )
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"content": []}}
            )

        tc, _ = build_test_client(handler)

        # 1) aggregation populates the namespace map (collision on 'search')
        list_resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert names == {"fs_search", "git_search", "git_commit"}

        # 2) tools/call with the namespaced name is routed to fs with the original tool name
        call_resp = tc.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "fs_search", "query": "x"},
            },
        )

        assert call_resp.status_code == 200
        forwarded_host, forwarded_body = seen[-1]
        assert forwarded_host == "fs-mcp.internal"
        assert forwarded_body["params"]["name"] == "search"  # original name restored
        assert forwarded_body["params"]["query"] == "x"

    def test_tools_call_without_route_falls_back_to_header(self):
        tc, _ = build_test_client(echo_handler)
        resp = tc.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "unknown_tool"},
            },
            headers={"x-mcp-server": "git"},
        )

        assert resp.status_code == 200
        assert resp.json()["result"] == {"echo": "tools/call"}
