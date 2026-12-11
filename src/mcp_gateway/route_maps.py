"""Route maps для FastMCP.from_openapi — общие для gateway и per-service серверов.

Порядок важен: первое совпадение побеждает (семантика fastmcp 2.x):

1. Служебные пути никогда не инструменты (даже с тегом agent).
2. Деструктивные/служебные методы — exclude. TRACE нет в Literal HttpMethod
   fastmcp, но dataclass его не валидирует — runtime ок.
3. Белый список: теги ``agent`` → прямые инструменты.
4. Длинный хвост → exclude (доступен через invoke_operation).
"""

from fastmcp.server.openapi import MCPType, RouteMap

BASE_ROUTE_MAPS: list[RouteMap] = [
    # 1. Служебные пути — никогда не инструменты.
    RouteMap(pattern=r"^/(internal|admin|health)/.*", mcp_type=MCPType.EXCLUDE),
    # 2. Деструктивные/служебные методы.
    RouteMap(methods=["DELETE", "TRACE", "OPTIONS"], mcp_type=MCPType.EXCLUDE),
    # 3. Белый список: прямыми инструментами становятся только теги agent.
    RouteMap(tags={"agent"}, mcp_type=MCPType.TOOL),
    # 4. Длинный хвост — не инструменты, а цель для invoke_operation.
    RouteMap(pattern=r".*", mcp_type=MCPType.EXCLUDE),
]
