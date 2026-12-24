"""Week-3 integration tests: circuit breaker, retry with backoff + jitter,
bulkhead isolation and the payload-guard middleware.

Key acceptance scenario: after 5 consecutive timeouts from server "A", the
gateway stops sending it requests for ``recovery_timeout`` seconds while
server "B" keeps being served normally through the same client/pool.
"""

from __future__ import annotations

import json as _json

import httpx
import pytest
from fastapi.testclient import TestClient

from core.resilience import CircuitBreaker, CircuitState, RetryPolicy
from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import (
    BulkheadExhaustedError,
    CircuitOpenError,
    DownstreamClient,
    UpstreamBadResponseError,
    UpstreamTimeoutError,
)
from tests.conftest import FS_SERVER, GIT_SERVER, make_settings

PAYLOAD = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


# --------------------------------------------------------------------------- #
# Test doubles (deterministic clock / sleeper / rng)
# --------------------------------------------------------------------------- #
class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RecordingSleeper:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def top_rng(lo: float, hi: float) -> float:
    """Deterministic full-jitter rng that always returns the cap."""
    return hi


def make_client(handler, clock=None, sleeper=None, **settings_overrides) -> DownstreamClient:
    settings = make_settings(**settings_overrides)
    return DownstreamClient(
        settings,
        transport=httpx.MockTransport(handler),
        time_func=clock or FakeClock(),
        sleep=sleeper or RecordingSleeper(),
        rng=top_rng,
    )


def build_gateway(handler, clock=None, sleeper=None, **settings_overrides):
    """Full app with a mock-transport client (CB/retry/bulkhead active)."""
    settings = make_settings(**settings_overrides)
    app = create_app(settings)
    mock_client = DownstreamClient(
        settings,
        transport=httpx.MockTransport(handler),
        time_func=clock or FakeClock(),
        sleep=sleeper or RecordingSleeper(),
        rng=top_rng,
    )
    tc = TestClient(app)
    tc.__enter__()
    app.state.downstream_client = mock_client
    app.state.aggregator = ToolsAggregator(app.state.registry, mock_client)
    return tc, mock_client


def echo_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}})


# --------------------------------------------------------------------------- #
# CircuitBreaker — unit
# --------------------------------------------------------------------------- #
class TestCircuitBreakerUnit:
    def test_opens_after_failure_threshold(self):
        cb = CircuitBreaker(failure_threshold=5, recovery_timeout_s=30.0)
        for _ in range(4):
            assert cb.allow_request()
            cb.record_failure()
        cb.record_failure()  # 5th consecutive failure
        assert cb.state is CircuitState.OPEN
        assert not cb.allow_request()

    def test_recovery_window_then_half_open_probe(self):
        clock = FakeClock()
        cb = CircuitBreaker(failure_threshold=5, recovery_timeout_s=30.0, time_func=clock)
        for _ in range(5):
            cb.record_failure()

        clock.advance(29.9)
        assert not cb.allow_request()  # still OPEN

        clock.advance(0.1)  # full 30s elapsed
        assert cb.state is CircuitState.HALF_OPEN
        assert cb.allow_request()  # probe allowed

        cb.record_success()
        assert cb.state is CircuitState.CLOSED
        assert cb.failure_count == 0

    def test_half_open_failure_reopens(self):
        clock = FakeClock()
        cb = CircuitBreaker(failure_threshold=5, recovery_timeout_s=30.0, time_func=clock)
        for _ in range(5):
            cb.record_failure()
        clock.advance(30.0)

        assert cb.allow_request()  # probe
        cb.record_failure()  # probe failed → OPEN again
        assert cb.state is CircuitState.OPEN
        assert not cb.allow_request()

        clock.advance(30.0)
        assert cb.allow_request()  # next window allows a new probe


# --------------------------------------------------------------------------- #
# RetryPolicy — unit
# --------------------------------------------------------------------------- #
class TestRetryPolicy:
    def test_exponential_backoff_capped(self):
        policy = RetryPolicy(max_attempts=4, base_delay_s=0.25, max_delay_s=2.0, rng=top_rng)
        assert [policy.delay_for(a) for a in (1, 2, 3, 4)] == [0.25, 0.5, 1.0, 2.0]

    def test_full_jitter_stays_within_bounds(self):
        policy = RetryPolicy(base_delay_s=0.25, max_delay_s=2.0)  # default rng=random.uniform
        for attempt in range(1, 6):
            delay = policy.delay_for(attempt)
            cap = min(policy.max_delay_s, policy.base_delay_s * 2 ** (attempt - 1))
            assert 0.0 <= delay <= cap


# --------------------------------------------------------------------------- #
# Retry behaviour in DownstreamClient
# --------------------------------------------------------------------------- #
class TestClientRetry:
    async def test_idempotent_call_retries_then_succeeds(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    raise httpx.ReadTimeout("read timed out", request=request)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "read_file"}]}})

        sleeper = RecordingSleeper()
        client = make_client(handler, sleeper=sleeper)

        data = await client.call(FS_SERVER, PAYLOAD, allow_retry=True)

        assert data["result"]["tools"] == [{"name": "read_file"}]
        assert attempts["n"] == 3
        assert sleeper.delays == [0.25, 0.5]  # exponential backoff with jitter cap

    async def test_tools_call_not_retried_by_default(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            raise httpx.ReadTimeout("read timed out", request=request)

        sleeper = RecordingSleeper()
        client = make_client(handler, sleeper=sleeper)

        with pytest.raises(UpstreamTimeoutError):
            await client.call(FS_SERVER, PAYLOAD)  # allow_retry defaults to False

        assert attempts["n"] == 1  # single shot — no duplicated side effects
        assert sleeper.delays == []

    async def test_503_is_retried_when_allowed(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "git-mcp.internal":
                attempts["n"] += 1
                if attempts["n"] <= 2:
                    return httpx.Response(503, text="unavailable")
            return echo_handler(request)

        client = make_client(handler)
        data = await client.call(GIT_SERVER, PAYLOAD, allow_retry=True)

        assert data["result"]["echo"] == "tools/list"
        assert attempts["n"] == 3

    async def test_500_is_not_retryable(self):
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                attempts["n"] += 1
                return httpx.Response(500, text="boom")
            return echo_handler(request)

        client = make_client(handler)
        with pytest.raises(UpstreamBadResponseError) as exc_info:
            await client.call(FS_SERVER, PAYLOAD, allow_retry=True)

        assert exc_info.value.status_code == 500
        assert attempts["n"] == 1  # 500 is not in {502, 503, 504}


# --------------------------------------------------------------------------- #
# Circuit breaker — integration (key acceptance scenario)
# --------------------------------------------------------------------------- #
class TestCircuitBreakerIntegration:
    async def test_five_timeouts_open_circuit_server_b_unaffected(self):
        clock = FakeClock()
        state = {"fs_attempts": 0, "fs_recovered": False}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                state["fs_attempts"] += 1
                if not state["fs_recovered"]:
                    raise httpx.ReadTimeout("read timed out", request=request)
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "git_tool"}]}},
            )

        client = make_client(handler, clock=clock)

        # --- 5 consecutive timeouts from server A ------------------------------
        for _ in range(5):
            with pytest.raises(UpstreamTimeoutError):
                await client.call(FS_SERVER, PAYLOAD)

        assert state["fs_attempts"] == 5
        assert client.breaker("fs").state is CircuitState.OPEN

        # --- 6th call rejected locally: zero additional network load ------------
        with pytest.raises(CircuitOpenError) as exc_info:
            await client.call(FS_SERVER, PAYLOAD)
        assert "temporarily unavailable" in exc_info.value.message
        assert state["fs_attempts"] == 5  # gateway stopped sending requests to A

        # --- server B keeps being served through the same client/pool -----------
        data = await client.call(GIT_SERVER, PAYLOAD)
        assert data["result"]["tools"] == [{"name": "git_tool"}]
        assert client.breaker("git").state is CircuitState.CLOSED

        # --- recovery window elapses → probe allowed, success closes CB ---------
        clock.advance(30.0)
        state["fs_recovered"] = True
        data = await client.call(FS_SERVER, PAYLOAD)

        assert data["result"]["ok"] is True
        assert state["fs_attempts"] == 6  # exactly one probe hit the network
        assert client.breaker("fs").state is CircuitState.CLOSED


# --------------------------------------------------------------------------- #
# Bulkhead — per-server isolation
# --------------------------------------------------------------------------- #
class TestBulkhead:
    async def test_full_bulkhead_sheds_locally_and_isolates_other_server(self):
        seen_hosts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_hosts.append(request.url.host)
            return echo_handler(request)

        client = make_client(handler, downstream_max_concurrency_per_server=1)

        bulkhead = client.bulkhead("fs")
        await bulkhead.__aenter__()  # hold the only permit (storm of slow requests)
        try:
            with pytest.raises(BulkheadExhaustedError) as exc_info:
                await client.call(FS_SERVER, PAYLOAD)
            assert "at capacity" in exc_info.value.message
            assert seen_hosts == []  # rejected before any network I/O

            # server B is unaffected — its bulkhead and pool share are intact
            data = await client.call(GIT_SERVER, PAYLOAD)
            assert data["result"]["echo"] == "tools/list"
            assert seen_hosts == ["git-mcp.internal"]
        finally:
            await bulkhead.__aexit__(None, None, None)

    async def test_bulkhead_limit_comes_from_settings(self):
        client = make_client(echo_handler)
        assert client.bulkhead("fs").max_concurrency == 32
        await client.aclose()


# --------------------------------------------------------------------------- #
# Gateway level: CB + payload guard middleware end-to-end
# --------------------------------------------------------------------------- #
class TestGatewayLevel:
    def test_circuit_open_at_gateway_returns_minus_32000_without_network(self):
        state = {"fs_attempts": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "fs-mcp.internal":
                state["fs_attempts"] += 1
                raise httpx.ReadTimeout("read timed out", request=request)
            return echo_handler(request)

        tc, _ = build_gateway(handler)

        # 5 sequential timeouts through the gateway (tools/call → no retry)
        for _ in range(5):
            resp = tc.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"x-mcp-server": "fs"},
            )
            assert resp.json()["error"]["code"] == -32000
        assert state["fs_attempts"] == 5

        # 6th request: rejected by the open circuit, still no network hit
        resp = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "fs"},
        )
        body = resp.json()
        assert body["error"]["code"] == -32000
        assert "temporarily unavailable" in body["error"]["message"]
        assert state["fs_attempts"] == 5

        # server B keeps working
        resp_b = tc.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"x-mcp-server": "git"},
        )
        assert resp_b.json()["result"] == {"echo": "ping"}

    def test_payload_guard_middleware_rejects_oversized_body(self):
        tc, _ = build_gateway(echo_handler, max_payload_bytes=64)
        big_body = b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"blob": "' + b"x" * 200 + b"}}"

        resp = tc.post("/mcp", content=big_body, headers={"content-type": "application/json"})

        assert resp.status_code == 413
        assert resp.json()["error"]["code"] == -32600

    def test_payload_guard_fast_path_on_content_length(self):
        tc, _ = build_gateway(echo_handler, max_payload_bytes=64)
        body = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'

        resp = tc.post("/mcp", content=body, headers={"content-length": "9999"})

        assert resp.status_code == 413
