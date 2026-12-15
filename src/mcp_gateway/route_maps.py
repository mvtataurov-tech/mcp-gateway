"""Route maps для FastMCP.from_openapi — общие и per-service.

Порядок важен: первое совпадение побеждает (семантика fastmcp 2.x):

1. Служебные пути никогда не инструменты (даже с тегом agent).
2. Деструктивные/служебные методы — exclude. TRACE нет в Literal HttpMethod
   fastmcp, но dataclass его не валидирует — runtime ок.
3. Белый список: теги ``agent`` → прямые инструменты.
4. Длинный хвост → exclude (доступен через invoke_operation).

``build_service_route_maps(policy)`` отличается от BASE только пунктом 2:
пока ``expose_destructive=false``, DELETE исключается наряду с TRACE/OPTIONS;
при true DELETE с тегом agent может стать инструментом.
"""

from fastmcp.server.openapi import MCPType, RouteMap
from fastmcp.utilities.openapi.models import HttpMethod

from .service_policy import ServicePolicy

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


def build_service_route_maps(policy: ServicePolicy) -> list[RouteMap]:
    """Route maps per-service с учётом ``expose_destructive`` политики."""
    # FIX: fastmcp 2.14+ типизирует RouteMap.methods как list[HttpMethod];
    # list[str] больше не принимается mypy.
    excluded_methods: list[HttpMethod] = ["TRACE", "OPTIONS"]
    if not policy.expose_destructive:
        excluded_methods.insert(0, "DELETE")
    return [
        RouteMap(pattern=r"^/(internal|admin|health)/.*", mcp_type=MCPType.EXCLUDE),
        RouteMap(methods=excluded_methods, mcp_type=MCPType.EXCLUDE),
        RouteMap(tags={"agent"}, mcp_type=MCPType.TOOL),
        RouteMap(pattern=r".*", mcp_type=MCPType.EXCLUDE),
    ]
