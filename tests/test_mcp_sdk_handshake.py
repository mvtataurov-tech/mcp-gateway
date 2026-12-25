"""Full handshake with the official MCP SDK client through the gateway.

Two real (stateful) MCP servers and the gateway run on local sockets; the agent
is the SDK's ``ClientSession``: initialize → tools/list → tools/call → ping.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
import uvicorn

from core.config import MCPServerConfig
from main import create_app
from tests.conftest import make_settings

mcp = pytest.importorskip("mcp")
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402


@contextlib.asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


def downstream(name: str) -> Any:
    server = MCPServer(name)

    @server.tool()
    def whoami(text: str) -> str:
        return f"{name}:{text}"

    return server.streamable_http_app()


@pytest.mark.parametrize("names", [["alpha"], ["alpha", "beta"]], ids=["one", "two"])
async def test_official_sdk_client_completes_the_handshake(names):
    async with contextlib.AsyncExitStack() as stack:
        servers = []
        for name in names:
            url = await stack.enter_async_context(serve(downstream(name)))
            servers.append(MCPServerConfig(name=name, url=f"{url}/mcp"))
        gateway = await stack.enter_async_context(
            serve(create_app(make_settings(mcp_servers=servers, tool_cache_enabled=True)))
        )

        async with streamable_http_client(f"{gateway}/mcp") as streams:
            async with mcp.ClientSession(streams[0], streams[1]) as session:
                await asyncio.wait_for(session.initialize(), 15)
                listed = await asyncio.wait_for(session.list_tools(), 15)
                tools = sorted(tool.name for tool in listed.tools)
                expected = ["whoami"] if len(names) == 1 else ["alpha_whoami", "beta_whoami"]
                assert tools == expected
                for tool, name in zip(expected, names, strict=True):
                    result = await asyncio.wait_for(session.call_tool(tool, {"text": "hi"}), 15)
                    assert result.content[0].text == f"{name}:hi"
                await asyncio.wait_for(session.send_ping(), 15)
