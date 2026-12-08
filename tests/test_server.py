"""Тесты сервера: создание экземпляра FastMCP."""

from mcp_gateway.server import create_server


def test_create_server_instance() -> None:
    server = create_server()
    assert server is not None
    assert server.name == "mcp-gateway"
