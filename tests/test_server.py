"""Тесты сервера: создание экземпляра FastMCP."""

from mcp_gateway.config import Settings
from mcp_gateway.server import create_server


async def test_create_server_instance() -> None:
    # FIX(async-spec): create_server стал корутиной (mount_services грузит спеки
    # сервисов через httpx.AsyncClient) — вызываем с await.
    # FIX: явные settings вместо get_settings() из env — auth_enabled=False
    # обходит валидатор _validate_auth_jwks (тест не про Bearer-защиту).
    server = await create_server(
        settings=Settings(_env_file=None, auth_enabled=False)  # type: ignore[call-arg]
    )
    assert server is not None
    assert server.name == "mcp-gateway"
