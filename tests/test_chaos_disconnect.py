"""Week-7 chaos-lite: mcp-server drops the connection mid-request.

Scenario matrix:
  * JSON body reset mid-stream   → typed UpstreamNetworkError → -32000 (the
    week-7 fix: previously httpx.ReadError escaped ``aread()`` as a raw 500);
  * SSE complete frame + reset   → collected frames win, the agent still gets
    its result (graceful session completion despite the break);
  * SSE mid-stream timeout       → -32000 "timed out";
  * leak audit                   → after N disconnects: bulkhead permits all
    released, breaker OPEN rejects locally (no network I/O), recovery window
    elapses → probe succeeds → CLOSED again; no stale session entries.
"""

from __future__ import annotations

import json as _json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi.testclient import TestClient

from core.resilience import CircuitState
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TruncatingStream(httpx.AsyncByteStream):
    """Yields chunks, then kills the connection (or times out) mid-body."""

    def __init__(
        self, chunks: list[bytes], *, fail_with: type[Exception] = httpx.ReadError
    ) -> None:
        self._chunks = chunks
        self._fail_with = fail_with

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        raise self._fail_with("chaos: connection died mid-body")


def _sse_frame(request_id: Any, result: dict[str, Any]) -> bytes:
    envelope = {"jsonrpc": "2.0", "id": request_id, "result": result}
    return f"event: message\ndata: {_json.dumps(envelope)}\n\n".encode()


def json_disconnect_handler(request: httpx.Request) -> httpx.Response:
    """Committed 200 + JSON content-type, body cut mid-object."""
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=TruncatingStream([b'{"jsonrpc": "2.0", "id": 1, "res']),
    )


def sse_complete_then_reset_handler(request: httpx.Request) -> httpx.Response:
    """Full SSE frame delivered, THEN the connection resets."""
    body = _json.loads(request.content)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=TruncatingStream([_sse_frame(body.get("id"), {"ok": True})]),
    )


def sse_timeout_handler(request: httpx.Request) -> httpx.Response:
    """Partial SSE frame, then a read timeout instead of the rest."""
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=TruncatingStream([b'event: message\ndata: {"jsonrpc"'], fail_with=httpx.ReadTimeout),
    )


def healthy_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"ok": True}}
    )


def build(handler, **client_kwargs) -> tuple[TestClient, DownstreamClient]:
    settings = make_settings()
    app = create_app(settings)
    client = DownstreamClient(settings, transport=httpx.MockTransport(handler), **client_kwargs)
    tc = TestClient(app)
    tc.__enter__()
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    return tc, client


def tools_call(req_id: int = 7) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": "invoke_operation"},
    }


# --------------------------------------------------------------------------- #
# Mid-request disconnects
# --------------------------------------------------------------------------- #
class TestMidRequestDisconnects:
    def test_json_body_reset_maps_to_sanitized_minus_32000(self):
        tc, _ = build(json_disconnect_handler)
        resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})

        assert resp.status_code == 200  # never a raw 500
        body = resp.json()
        assert body["id"] == 7
        assert body["error"]["code"] == -32000
        assert "unreachable" in body["error"]["message"].lower()
        # sanitized: no internal topology leaked to the agent
        assert "fs-mcp.internal" not in resp.text

    def test_sse_complete_frame_then_reset_still_delivers_result(self):
        """Graceful session completion: frames collected before the break win."""
        tc, _ = build(sse_complete_then_reset_handler)
        resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})

        assert resp.status_code == 200
        assert resp.json() == {"jsonrpc": "2.0", "id": 7, "result": {"ok": True}}

    def test_sse_midstream_timeout_maps_to_minus_32000(self):
        tc, _ = build(sse_timeout_handler)
        resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})

        body = resp.json()
        assert body["error"]["code"] == -32000
        assert "timed out" in body["error"]["message"].lower()

    def test_disconnect_during_aggregation_degrades_gracefully(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                return json_disconnect_handler(request)
            body = _json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {"tools": [{"name": "search"}]},
                },
            )

        tc, _ = build(handler)
        resp = tc.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})

        result = resp.json()["result"]
        assert {t["name"] for t in result["tools"]} == {"git_search"}  # healthy git contributes
        assert set(result["_gateway_meta"]["degraded_servers"]) == {"fs"}
        assert "unreachable" in result["_gateway_meta"]["degraded_servers"]["fs"].lower()


# --------------------------------------------------------------------------- #
# Leak audit: no hanging connections, no stuck slots, clean CB cycle
# --------------------------------------------------------------------------- #
class TestNoLeaksAfterChaos:
    def test_breaker_opens_bulkhead_releases_and_recovery_closes(self):
        clock = FakeClock()
        state: dict[str, Any] = {"attempts": 0, "recovered": False}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                state["attempts"] += 1
                if not state["recovered"]:
                    return json_disconnect_handler(request)
            return healthy_handler(request)

        tc, client = build(handler, time_func=clock)

        # --- 5 disconnects: each must release its bulkhead permit -------------
        for _ in range(5):
            resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})
            assert resp.json()["error"]["code"] == -32000

        assert state["attempts"] == 5
        assert not client.bulkhead("fs").is_full()  # no leaked permits / hung slots
        assert client.breaker("fs").state is CircuitState.OPEN
        assert client.session_id("fs", None) is None  # no stale session entries

        # --- 6th call: rejected locally, zero additional network I/O ----------
        resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})
        assert "temporarily unavailable" in resp.json()["error"]["message"]
        assert state["attempts"] == 5

        # --- recovery window elapses → probe succeeds → CLOSED ----------------
        clock.advance(31.0)
        state["recovered"] = True
        resp = tc.post("/mcp", json=tools_call(), headers={"x-mcp-server": "fs"})

        assert resp.json()["result"] == {"ok": True}
        assert state["attempts"] == 6  # exactly one probe hit the network
        assert client.breaker("fs").state is CircuitState.CLOSED
        assert not client.bulkhead("fs").is_full()
