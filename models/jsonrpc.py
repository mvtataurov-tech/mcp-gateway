"""JSON-RPC 2.0 envelope models and helpers."""

from __future__ import annotations

from enum import IntEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class ErrorCode(IntEnum):
    """Standard JSON-RPC codes + gateway-specific extensions."""

    # --- standard -------------------------------------------------------------
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603

    # --- gateway extensions -----------------------------------------------------
    SERVER_ERROR = -32000  # upstream timeout / network failure (sanitized message)
    UNKNOWN_SERVER = -32001  # target MCP server not present in the registry
    # Week 6: the extension code -32001 is now semantically "Unauthorized" —
    # JWT validation failures, missing agent scopes and IdP exchange rejections.
    # Declared after UNKNOWN_SERVER it becomes an enum *alias* (same value), so
    # both names stay valid and existing unknown-server responses are unchanged.
    UNAUTHORIZED = -32001
    SESSION_NOT_FOUND = -32002  # downstream/gateway session expired → HTTP 404
    RATE_LIMITED = -32029  # HTTP 429


class JSONRPCRequest(BaseModel):
    """Incoming JSON-RPC 2.0 request."""

    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str = Field(min_length=1)
    params: dict[str, Any] | list[Any] | None = None

    @model_validator(mode="after")
    def _check_version(self) -> JSONRPCRequest:
        if self.jsonrpc != "2.0":
            raise ValueError("jsonrpc must be '2.0'")
        return self


def jsonrpc_error(code: int, message: str, data: Any = None) -> dict[str, Any]:
    """Build a JSON-RPC error object."""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return error


def jsonrpc_error_response(
    request_id: int | str | None, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    """Build a full JSON-RPC error response envelope."""
    return {"jsonrpc": "2.0", "id": request_id, "error": jsonrpc_error(code, message, data)}


def jsonrpc_success_response(request_id: int | str | None, result: Any) -> dict[str, Any]:
    """Build a full JSON-RPC success response envelope."""
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


MAX_JSON_DEPTH = 100


def exceeds_depth(value: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """True when containers nest deeper than ``limit`` (iterative, never recurses)."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False
