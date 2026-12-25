"""Week-7 property-based tests (Hypothesis): the gateway never returns 500.

Invariant under test:
    For ANY request body posted to ``POST /mcp`` — valid, malformed, batched,
    non-dict or even invalid UTF-8 — the gateway answers with HTTP 200 and a
    strict JSON-RPC envelope: exactly one of ``result``/``error``, and every
    error carries a known code (-32700…-32603 standard, -32000/-32001 gateway).

The app is built once per module (module-scoped fixture) so Hypothesis can run
hundreds of examples through the same ASGI stack cheaply.
"""

from __future__ import annotations

import json as _json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings

# --------------------------------------------------------------------------- #
# Strategies
# --------------------------------------------------------------------------- #
# Surrogates (category Cs) are blacklisted: they survive json.dumps but blow up
# on UTF-8 encoding inside httpx — an artifact of the generator, not a bug.
SAFE_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=24)

JSON_PRIMITIVES = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.floats(allow_nan=False, allow_infinity=False),
    SAFE_TEXT,
)

JSON_VALUES = st.recursive(
    JSON_PRIMITIVES,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(SAFE_TEXT, children, max_size=4),
    ),
    max_leaves=15,
)


@st.composite
def rpc_envelopes(draw) -> dict[str, Any]:
    """Random JSON-RPC-ish dicts: valid cores + missing keys + junk fields."""
    body: dict[str, Any] = {}
    if draw(st.booleans()):
        body["jsonrpc"] = draw(st.one_of(st.just("2.0"), SAFE_TEXT))
    if draw(st.booleans()):
        body["id"] = draw(JSON_VALUES)
    if draw(st.booleans()):
        body["method"] = draw(
            st.one_of(
                st.sampled_from(
                    ["ping", "tools/list", "tools/call", "resources/read", "weird/method"]
                ),
                SAFE_TEXT,
            )
        )
    if draw(st.booleans()):
        body["params"] = draw(st.one_of(st.none(), JSON_VALUES))
    # sprinkle junk keys (may collide with envelope fields — that's the point)
    for _ in range(draw(st.integers(min_value=0, max_value=2))):
        body[draw(SAFE_TEXT.filter(lambda k: len(k) > 0))] = draw(JSON_VALUES)
    return body


RAW_BODIES = st.one_of(
    st.binary(max_size=300),  # arbitrary bytes: invalid JSON and/or invalid UTF-8
    SAFE_TEXT.map(lambda text: text.encode("utf-8")),
)

# --------------------------------------------------------------------------- #
# Shared app under test (built once per module)
# --------------------------------------------------------------------------- #


def _echo_handler(request: httpx.Request) -> httpx.Response:
    body = _json.loads(request.content)
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {"echo": body["method"]}}
    )


@pytest.fixture(scope="module")
def gateway():
    settings = make_settings(auth_enabled=False)
    app = create_app(settings)
    client = DownstreamClient(settings, transport=httpx.MockTransport(_echo_handler))
    tc = TestClient(app)
    tc.__enter__()
    app.state.downstream_client = client
    app.state.aggregator = ToolsAggregator(app.state.registry, client)
    yield tc


# --------------------------------------------------------------------------- #
# Invariant assertions
# --------------------------------------------------------------------------- #
VALID_ERROR_CODES = frozenset(
    {-32700, -32600, -32601, -32602, -32603, -32000, -32001, -32002, -32029}
)


def assert_strict_envelope(body: Any) -> None:
    """The response must be a strict JSON-RPC envelope — never a FastAPI 500 page."""
    assert isinstance(body, dict), f"envelope must be a JSON object, got {type(body).__name__}"
    assert body.get("jsonrpc") == "2.0"
    has_result = "result" in body
    has_error = "error" in body
    assert has_result != has_error, "exactly one of result/error must be present"
    if has_error:
        error = body["error"]
        assert isinstance(error, dict)
        assert isinstance(error.get("code"), int)
        assert error["code"] in VALID_ERROR_CODES, f"unknown error code {error['code']}"
        assert isinstance(error.get("message"), str) and error["message"]


class TestNeverFiveHundred:
    @settings(max_examples=150, deadline=None)
    @given(body=rpc_envelopes())
    def test_generated_envelopes_never_500(self, gateway, body):
        resp = gateway.post("/mcp", json=body)
        if resp.status_code == 202:  # a valid notification gets no body
            assert isinstance(body, dict) and "id" not in body and not resp.content
            return
        assert resp.status_code == 200, f"HTTP {resp.status_code} for body={body!r}"
        assert_strict_envelope(resp.json())

    @settings(max_examples=100, deadline=None)
    @given(raw=RAW_BODIES)
    def test_raw_bytes_never_500(self, gateway, raw):
        resp = gateway.post("/mcp", content=raw, headers={"content-type": "application/json"})
        assert resp.status_code == 200
        assert_strict_envelope(resp.json())

    @settings(max_examples=50, deadline=None)
    @given(body=st.lists(JSON_VALUES, max_size=3))
    def test_batch_arrays_rejected_cleanly(self, gateway, body):
        resp = gateway.post("/mcp", json=body)
        assert resp.status_code == 200
        envelope = resp.json()
        assert_strict_envelope(envelope)
        if "error" in envelope:  # batches are explicitly rejected (-32600)
            assert envelope["error"]["code"] == -32600

    @settings(max_examples=25, deadline=None)
    @given(
        method=st.sampled_from(["ping", "tools/list"]),
        req_id=st.integers(min_value=1, max_value=10**6),
    )
    def test_valid_envelopes_always_succeed(self, gateway, method, req_id):
        resp = gateway.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": req_id, "method": method},
            headers={"x-mcp-server": "fs"},
        )
        assert resp.status_code == 200
        envelope = resp.json()
        assert "result" in envelope and "error" not in envelope
        assert envelope["id"] == req_id
