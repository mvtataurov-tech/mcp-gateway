"""Meta-tools поверх индекса эндпоинтов (кастомный паттерн).

Route maps оставляют прямыми инструментами только «белый список» (тег agent),
а длинный хвост эндпоинтов остаётся доступным через meta-tools:

  * search_operations(query, service?) — топ-10 кандидатов;
  * describe_operation(operation_id)   — схема + пример вызова;
  * invoke_operation(operation_id, params, limit?, fields?) — вызов через httpx.
"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from fastmcp import FastMCP

from .index import OperationInfo
from .index import search_operations as _search_index
from .shaping import DEFAULT_LIST_LIMIT, DEFAULT_MAX_CHARS, format_http_error, shape_payload


@dataclass(frozen=True)
class MetaTools:
    """Ссылки на исходные функции meta-tools (нужны тестам и отладке).

    Храним именно функции, а не результат @mcp.tool: в свежих fastmcp
    декоратор возвращает FunctionTool-обёртку, а не саму функцию.
    """

    search: Callable[..., Awaitable[list[dict[str, Any]]]]
    describe: Callable[..., Awaitable[dict[str, Any]]]
    invoke: Callable[..., Awaitable[dict[str, Any]]]


def _find_operation(
    operations: list[OperationInfo], operation_id: str
) -> OperationInfo | None:
    for op in operations:
        if op.operation_id == operation_id:
            return op
    return None


def _first_schema(request_body: dict[str, Any]) -> dict[str, Any] | None:
    content = request_body.get("content") or {}
    if not isinstance(content, dict):
        return None
    for media in content.values():
        if isinstance(media, dict) and isinstance(media.get("schema"), dict):
            schema: dict[str, Any] = media["schema"]
            return schema
    return None


def _example_value(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return "..."
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    by_type: dict[str, Any] = {
        "string": "...",
        "integer": 0,
        "number": 0.0,
        "boolean": False,
        "array": [],
        "object": {},
    }
    return by_type.get(str(schema.get("type")), "...")


def _example_request(op: OperationInfo) -> dict[str, Any]:
    """Пример корректного вызова: path-параметры плейсхолдерами + поля body."""
    example: dict[str, Any] = {}
    for param in op.parameters:
        if param.get("in") == "path":
            example[str(param["name"])] = f"<{param['name']}>"
    if op.request_body is not None:
        schema = _first_schema(op.request_body) or {}
        required = set(schema.get("required") or [])
        properties = schema.get("properties") or {}
        if isinstance(properties, dict):
            for name, sub in list(properties.items())[:10]:
                if name in required:
                    example[name] = _example_value(sub)
    return example


def _parse_fields(fields: str | None) -> list[str] | None:
    if not fields:
        return None
    parsed = [part.strip() for part in fields.split(",") if part.strip()]
    return parsed or None


def register_meta_tools(
    mcp: FastMCP,
    *,
    operations: list[OperationInfo],
    client: httpx.AsyncClient,
    limit: int = DEFAULT_LIST_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> MetaTools:
    """Регистрирует три meta-tools на экземпляре FastMCP.

    Декоратор вызываем явно (``mcp.tool(...)(fn)``), чтобы сохранить ссылки
    на исходные функции для MetaTools: в fastmcp 2.14+ декоратор возвращает
    FunctionTool, а не fn.
    """

    async def search_operations_tool(
        query: str, service: str | None = None
    ) -> list[dict[str, Any]]:
        found = _search_index(operations, query, service=service, limit=10)
        return [
            {
                "operation_id": op.operation_id,
                "method": op.method,
                "path": op.path,
                "summary": op.summary,
                "tags": list(op.tags),
            }
            for op in found
        ]

    mcp.tool(
        name="search_operations",
        description=(
            "Поиск по эндпоинтам внутренних сервисов. Возвращает до 10 кандидатов "
            "(operation_id, method, path, summary, tags). Используйте перед "
            "describe_operation/invoke_operation, если не знаете точный operation_id."
        ),
    )(search_operations_tool)

    async def describe_operation_tool(operation_id: str) -> dict[str, Any]:
        op = _find_operation(operations, operation_id)
        if op is None:
            return {
                "error": "not_found",
                "message": f"Неизвестный operation_id: {operation_id!r}",
                "hint": "Найдите id через search_operations.",
            }
        return {
            "operation_id": op.operation_id,
            "method": op.method,
            "path": op.path,
            "summary": op.summary,
            "description": op.description,
            "tags": list(op.tags),
            "parameters": [
                {
                    "name": param.get("name"),
                    "in": param.get("in"),
                    "required": bool(param.get("required", param.get("in") == "path")),
                    "schema": param.get("schema"),
                }
                for param in op.parameters
            ],
            "request_body_schema": _first_schema(op.request_body) if op.request_body else None,
            "responses": list(op.responses),
            "example_request": _example_request(op),
        }

    mcp.tool(
        name="describe_operation",
        description=(
            "Полное описание эндпоинта по operation_id: параметры, тело запроса, "
            "коды ответов и пример корректного вызова."
        ),
    )(describe_operation_tool)

    async def invoke_operation_tool(
        operation_id: str,
        params: dict[str, Any] | None = None,
        fields: str | None = None,
        page_limit: int | None = None,
    ) -> dict[str, Any]:
        op = _find_operation(operations, operation_id)
        if op is None:
            return {
                "error": "not_found",
                "message": f"Неизвестный operation_id: {operation_id!r}",
                "hint": "Найдите id через search_operations.",
            }

        arguments = params or {}
        param_by_name = {
            str(p["name"]): p for p in op.parameters if isinstance(p, dict) and "name" in p
        }

        # Валидация обязательных path-параметров до похода в сеть.
        missing = [
            name
            for name, p in param_by_name.items()
            if p.get("in") == "path"
            and bool(p.get("required", True))
            and name not in arguments
        ]
        if missing:
            return {
                "error": "missing_path_params",
                "message": f"Не переданы обязательные path-параметры: {', '.join(missing)}.",
                "example_request": _example_request(op),
            }

        url = op.path
        query_params: dict[str, Any] = {}
        for name, p in param_by_name.items():
            if name not in arguments:
                continue
            location = p.get("in")
            if location == "path":
                url = url.replace("{" + name + "}", str(arguments[name]))
            elif location == "query":
                query_params[name] = arguments[name]

        body: dict[str, Any] | None = None
        leftover = {k: v for k, v in arguments.items() if k not in param_by_name}
        if op.request_body is not None and leftover:
            body = leftover

        try:
            response = await client.request(
                op.method,
                url,
                params=query_params or None,
                json=body,
            )
        except httpx.HTTPError as exc:
            return {"error": "request_failed", "message": f"Сбой запроса: {exc}"}

        if response.status_code >= 400:
            example = json.dumps(_example_request(op), ensure_ascii=False)
            return format_http_error(
                response.status_code,
                body=response.text,
                headers=dict(response.headers),
                hint=f"Пример корректного вызова: {example}",
            )

        try:
            payload: Any = response.json()
        except ValueError:
            payload = response.text

        shaped = shape_payload(
            payload,
            limit=page_limit or limit,
            max_chars=max_chars,
            fields=_parse_fields(fields),
        )
        return {
            "operation_id": op.operation_id,
            "status_code": response.status_code,
            "result": shaped,
        }

    mcp.tool(
        name="invoke_operation",
        description=(
            "Вызывает эндпоинт внутреннего сервиса по operation_id. Параметры: path/query — "
            "по именам из describe_operation, остальное уходит в JSON-тело запроса. "
            "fields — проекция полей ответа (через запятую), page_limit — размер страницы списка."
        ),
    )(invoke_operation_tool)

    return MetaTools(
        search=search_operations_tool,
        describe=describe_operation_tool,
        invoke=invoke_operation_tool,
    )
