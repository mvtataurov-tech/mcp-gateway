"""Rate limit для meta-tools без обращения к downstream (FIX(audit2-14)).

Лимит в auth-hook'е httpx-клиента срабатывает только на реальный исходящий
вызов, поэтому ``search_operations``/``describe_operation`` (CPU-поиск по
индексу, без сети) оставались безлимитными. Middleware FastMCP применяет тот же
``RateLimiter`` к этим tool'ам; ``invoke_operation`` и сгенерированные tools
не считаются повторно — они лимитируются в downstream-hook'е.
"""

from collections.abc import Collection
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult
from mcp import types as mt

from .downstream import (
    RateLimitedError,
    UnidentifiableCallerError,
    _current_access_token,
    get_current_client_ip,
    resolve_caller_key,
)

DEFAULT_LIMITED_TOOLS = frozenset({"search_operations", "describe_operation"})


class MetaToolRateLimitMiddleware(Middleware):
    """Лимитирует tool'ы, не ходящие в downstream, по ключу вызывающего."""

    def __init__(self, rate_limiter: Any, tools: Collection[str] = DEFAULT_LIMITED_TOOLS) -> None:
        self._limiter = rate_limiter
        self._tools = frozenset(tools)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        if name in self._tools:
            access = _current_access_token()
            key = resolve_caller_key(access) if access is not None else None
            if key is None:
                ip = get_current_client_ip()
                key = f"ip:{ip}" if ip else None
            if key is None:
                raise UnidentifiableCallerError(name)
            result = await self._limiter.check(f"meta:{key}")
            if not result.allowed:
                raise RateLimitedError(key, result.retry_after)
        return await call_next(context)
