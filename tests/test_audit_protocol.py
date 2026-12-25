"""Audit items about the MCP protocol: handshake, routing, sessions, odd input."""

from __future__ import annotations

import json

import httpx
import pytest

from core.config import MCPServerConfig
from core.sessions import GATEWAY, SessionCodec, principal_of
from core.sse import SSELineSplitter, SSEMessageParser, extract_response_message
from models.jsonrpc import MAX_JSON_DEPTH, exceeds_depth
from services.downstream_client import UpstreamBadResponseError
from tests.conftest import FS_SERVER, make_client, make_settings
from tests.gateway_helpers import Gateway, reply, rpc, tools_reply


def echo(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    if "id" not in body:
        return httpx.Response(202)
    if body["method"] == "tools/list":
        return tools_reply(request, "read")
    return reply(request, {"method": body["method"]})


# --------------------------------------------------------------- handshake --
@pytest.mark.parametrize(
    ("asked", "answered"),
    [("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-11-25"), (None, "2025-11-25")],
)
def test_initialize_is_answered_locally_with_several_servers(asked, answered):
    gateway = Gateway(echo)
    params = {"protocolVersion": asked} if asked else None

    response = gateway.post(rpc("initialize", params))

    assert response.json()["result"]["protocolVersion"] == answered
    assert response.headers["mcp-session-id"].startswith("gw1.")
    assert gateway.post(rpc("ping")).json()["result"] == {}


def test_notifications_get_202_and_never_an_error():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["method"])
        if len(seen) > 1:
            return httpx.Response(500)
        return httpx.Response(202)

    gateway = Gateway(handler)
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    assert gateway.post(note).status_code == 202  # no target: swallowed
    assert gateway.post(note, x_mcp_server="fs").status_code == 202  # forwarded
    failed = gateway.post(note, x_mcp_server="fs")  # downstream broke: still 202
    assert failed.status_code == 202 and failed.content == b""
    assert seen == ["notifications/initialized"] * 2


def test_notification_with_forged_session_is_rejected():
    gateway = Gateway(echo)
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    response = gateway.post(note, x_mcp_server="fs", mcp_session_id="gw1.a.b.c")

    assert response.status_code == 404


# ----------------------------------------------------------------- routing --
@pytest.mark.parametrize("params", [None, {}, {"name": ""}, {"name": 5}, ["read"]])
def test_tools_call_requires_a_name(params):
    response = Gateway(echo).post(rpc("tools/call", params), x_mcp_server="fs")

    assert response.json()["error"]["code"] in (-32602, -32600)


def test_unknown_tool_is_rejected_when_it_cannot_be_routed():
    response = Gateway(echo).post(rpc("tools/call", {"name": "ghost"}))

    assert response.json()["error"] == {"code": -32602, "message": "Unknown tool"}


def test_alias_with_explicit_server_loads_the_route_map_first():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return echo(request)

    Gateway(handler).post(rpc("tools/call", {"name": "fs_read"}), x_mcp_server="fs")

    assert seen[-1]["params"] == {"name": "read"}


def test_tool_names_do_not_change_when_a_server_goes_down():
    down: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in down:
            return httpx.Response(503)
        return tools_reply(request, "read" if request.url.host.startswith("fs") else "log")

    gateway = Gateway(handler)

    def listed() -> list[str]:
        return [t["name"] for t in gateway.post(rpc("tools/list")).json()["result"]["tools"]]

    assert listed() == ["fs_read", "git_log"]
    down.add("git-mcp.internal")
    assert listed() == ["fs_read", "git_log"]  # last known list is kept, names stable


async def test_duplicate_tool_names_from_one_server_are_dropped():
    gateway = Gateway(lambda request: tools_reply(request, "read", "read"), mcp_servers=[FS_SERVER])

    result = gateway.post(rpc("tools/list")).json()["result"]

    assert [t["name"] for t in result["tools"]] == ["read"]


def test_duplicate_server_names_are_refused():
    with pytest.raises(ValueError, match="duplicate MCP server names"):
        make_settings(mcp_servers=[FS_SERVER, FS_SERVER])


# ---------------------------------------------------------------- sessions --
def test_two_callers_never_see_each_others_session():
    codec = SessionCodec(b"k")
    alice = principal_of({"sub": "alice", "iss": "idp"}, "token-a")
    bob = principal_of({"sub": "bob", "iss": "idp"}, "token-b")

    wrapped = codec.wrap("fs", "secret-session", alice)

    assert "secret-session" not in wrapped
    assert codec.unwrap(wrapped, alice) == ("fs", "secret-session")
    assert codec.unwrap(wrapped, bob) is None
    assert codec.unwrap(wrapped, None) is None


@pytest.mark.parametrize(
    "token",
    ["", "plain", "gw1.", "gw1.a.b", "gw1.a.b.c.d", "gw1._w.YQ.x", "gw1.a.YQ.x", "gw1.YQ.YQ.ö"],
)
def test_malformed_session_tokens_are_rejected(token):
    assert SessionCodec(b"k").unwrap(token, None) is None


def test_session_key_sources():
    shared = SessionCodec.from_settings(make_settings(session_secret="s"))
    other = SessionCodec.from_settings(make_settings(session_secret="s"))
    assert other.unwrap(shared.wrap("fs", "1", None), None) == ("fs", "1")

    random_a = SessionCodec.from_settings(make_settings())
    random_b = SessionCodec.from_settings(make_settings())
    assert random_b.unwrap(random_a.wrap("fs", "1", None), None) is None


def stateful(
    log: list[tuple[str, str | None]], *, issue: bool = True, expired: set[str] | None = None
):
    """A server that needs a session: 400 without one, 404 for an expired one."""
    counter = iter(range(1, 100))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        session = request.headers.get("mcp-session-id")
        log.append((body["method"], session))
        if body["method"] == "initialize":
            headers = {"mcp-session-id": f"s{next(counter)}"} if issue else {}
            return reply(request, {}, **headers)
        if "id" not in body:
            return httpx.Response(202)
        if session is None:
            return httpx.Response(400)
        if expired and session in expired:
            return httpx.Response(404)
        if body["method"] == "tools/list":
            return tools_reply(request, "read")
        return reply(request, {"session": session})

    return handler


def test_gateway_session_keys_downstream_sessions_per_agent():
    log: list[tuple[str, str | None]] = []
    gateway = Gateway(stateful(log))
    first = gateway.post(rpc("initialize")).headers["mcp-session-id"]
    second = gateway.post(rpc("initialize")).headers["mcp-session-id"]
    call = rpc("tools/call", {"name": "fs_read"})

    a1 = gateway.post(call, mcp_session_id=first).json()["result"]["session"]
    a2 = gateway.post(call, mcp_session_id=first).json()["result"]["session"]
    b1 = gateway.post(call, mcp_session_id=second).json()["result"]["session"]

    assert a1 == a2 and a1 != b1


def test_anonymous_caller_without_session_gets_a_one_off_session():
    log: list[tuple[str, str | None]] = []
    gateway = Gateway(stateful(log))
    call = rpc("tools/call", {"name": "fs_read"})

    one = gateway.post(call).json()["result"]["session"]
    two = gateway.post(call).json()["result"]["session"]

    assert one != two


def test_gateway_session_is_the_key_for_the_agents_wrapped_id():
    gateway = Gateway(echo)
    token = gateway.app.state.session_codec.wrap(GATEWAY, "x", None)

    assert (
        gateway.post(rpc("resources/list"), x_mcp_server="fs", mcp_session_id=token).status_code
        == 200
    )


def test_expired_caller_session_is_404():
    gateway = Gateway(stateful([], expired={"gone"}))
    token = gateway.app.state.session_codec.wrap("fs", "gone", None)

    response = gateway.post(rpc("resources/list"), x_mcp_server="fs", mcp_session_id=token)

    assert response.status_code == 404 and response.json()["error"]["code"] == -32002


async def test_managed_session_is_reopened_after_expiry():
    log: list[tuple[str, str | None]] = []
    expired: set[str] = set()
    client = make_client(stateful(log, expired=expired))
    payload = rpc("resources/list")

    first = await client.call(FS_SERVER, payload, principal="p")
    expired.add("s1")
    second = await client.call(FS_SERVER, payload, principal="p")

    assert (first["result"]["session"], second["result"]["session"]) == ("s1", "s2")
    assert client.session_id("fs", "p") == "s2"
    assert ("notifications/initialized", "s1") in log


@pytest.mark.parametrize("issue", [False, True])
async def test_original_error_survives_a_useless_handshake(issue):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return reply(request, {}, **({"mcp-session-id": "s"} if issue else {}))
        return httpx.Response(400)  # even notifications/initialized is refused

    with pytest.raises(UpstreamBadResponseError) as excinfo:
        await make_client(handler).call(FS_SERVER, rpc("resources/list"), principal="p")

    assert excinfo.value.status_code == 400


async def test_no_handshake_when_the_caller_owns_the_session():
    log: list[tuple[str, str | None]] = []
    client = make_client(lambda request: log.append(("x", None)) or httpx.Response(400))

    with pytest.raises(UpstreamBadResponseError):
        await client.call(FS_SERVER, rpc("resources/list"), session="mine")

    assert len(log) == 1


# ------------------------------------------------------------ response shape --
@pytest.mark.parametrize(
    "body",
    [
        [1],
        {"id": 1, "result": {}},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "result": {}, "error": {"code": 1}},
        {"jsonrpc": "2.0", "id": 2, "result": {}},
        {"jsonrpc": "2.0", "id": "1", "result": {}},
        {"jsonrpc": "2.0", "id": True, "result": {}},
        {"jsonrpc": "2.0", "id": 1, "error": "boom"},
        {"jsonrpc": "2.0", "id": 1, "error": {"code": "x"}},
    ],
)
async def test_invalid_downstream_responses_are_rejected(body):
    client = make_client(lambda request: httpx.Response(200, json=body))

    with pytest.raises(UpstreamBadResponseError):
        await client.call(FS_SERVER, rpc("ping"))


async def test_error_with_null_id_is_accepted():
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse"}}
    client = make_client(lambda request: httpx.Response(200, json=body))

    assert await client.call(FS_SERVER, rpc("ping")) == body


@pytest.mark.parametrize("status", [301, 302])
async def test_redirects_are_errors(status):
    client = make_client(lambda request: httpx.Response(status, headers={"location": "http://x"}))

    with pytest.raises(UpstreamBadResponseError):
        await client.call(FS_SERVER, rpc("ping"))


def test_deeply_nested_json_is_refused():
    deep: object = 1
    for _ in range(MAX_JSON_DEPTH + 1):
        deep = [deep]

    assert exceeds_depth(deep) and not exceeds_depth({"a": [1, {"b": 2}]})
    gateway = Gateway(echo)
    response = gateway.post(rpc("ping", {"x": deep}))
    assert response.json()["error"]["code"] == -32600
    huge = gateway.client.post("/mcp", content=b"[" * 100_000 + b"]" * 100_000)
    assert huge.status_code == 200 and "error" in huge.json()


# --------------------------------------------------------------------- SSE --
FRAME = 'data: {"jsonrpc":"2.0","id":1,"result":{"text":"a\u2028b\u2029c\x85d — ё"}}\n\n'


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_sse_survives_any_chunking_and_unicode_separators(newline, size):
    raw = ("\ufeff" + FRAME.replace("\n", newline)).encode("utf-8")
    splitter, parser = SSELineSplitter(), SSEMessageParser()
    messages: list[dict] = []
    for start in range(0, len(raw), size):
        for line in splitter.feed(raw[start : start + size]):
            messages += parser.feed(line)

    found = extract_response_message(messages, 1)

    assert found is not None and found["result"]["text"] == "a\u2028b\u2029c\x85d — ё"


def test_sse_parser_ignores_recursion_bombs():
    parser = SSEMessageParser()
    parser.feed("data: " + "[" * 100_000)

    assert parser.feed("") == []


# -------------------------------------------------------------- unknown ids --
def test_two_authorization_spellings_collapse_into_one():
    server = MCPServerConfig(
        name="fs", url="http://fs-mcp.internal/mcp", headers={"Authorization": "Bearer static"}
    )
    for spelling in ("authorization", "Authorization", "AUTHORIZATION"):
        headers = make_client(echo)._outbound_headers(server, {spelling: "Bearer exchanged"})

        assert headers.get_list("authorization") == ["Bearer exchanged"]
