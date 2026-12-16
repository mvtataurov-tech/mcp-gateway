"""Meta-tools поверх индекса эндпоинтов (кастомный паттерн).

Route maps оставляют прямыми инструментами только «белый список» (тег agent),
а длинный хвост эндпоинтов остаётся доступным через meta-tools:

  * search_operations(query, service?) — топ-10 кандидатов;
  * describe_operation(operation_id)   — схема + пример вызова;
  * invoke_operation(operation_id, params, limit?, fields?) — вызов через httpx.
"""

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from fastmcp import FastMCP

from .index import OperationInfo
from .index import search_operations as _search_index
from .shaping import (
    DEFAULT_LIST_LIMIT,
    DEFAULT_MAX_CHARS,
    format_http_error,
    read_limited_body,
    request_limited,
    shape_payload,
)
from .utils import InvalidPathParamError, clamp, encode_path_param

# FIX(N4): незаменённый path-плейсхолдер после подстановки — ошибка, не запрос.
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}")
# FIX(N13): границы page_limit для invoke_operation.
_PAGE_LIMIT_MIN = 1
_PAGE_LIMIT_MAX = 100


@dataclass(frozen=True)
class MetaTools:
    """Ссылки на исходные функции meta-tools (нужны тестам и отладке).

    Храним именно функции, а не результат @mcp.tool: в свежих fastmcp
    декоратор возвращает FunctionTool-обёртку, а не саму функцию.
    """

    search: Callable[..., Awaitable[list[dict[str, Any]]]]
    describe: Callable[..., Awaitable[dict[str, Any]]]
    invoke: Callable[..., Awaitable[dict[str, Any]]]


def _find_operation(operations: list[OperationInfo], operation_id: str) -> OperationInfo | None:
    """Первая операция с данным id (дубли логируются при построении индекса)."""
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


_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
# Заголовки, которые параметры операции переопределять не вправе (авторизация и
# служебные заголовки шлюза/транспорта).
_FORBIDDEN_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "host",
        "content-length",
        "transfer-encoding",
        "cookie",
        "x-tenant-id",
        "x-real-ip",
        "forwarded",
        "via",
        "connection",
        "keep-alive",
        "upgrade",
        "te",
        "trailer",
        "expect",
    }
)
# FIX(audit4-4): семейства служебных заголовков (подмена IP/identity downstream-сервису).
_FORBIDDEN_HEADER_PREFIXES = ("x-forwarded-", "proxy-", "x-user-", "x-auth-", "x-gateway-")


def _is_forbidden_header(name: str, extra: frozenset[str] = frozenset()) -> bool:
    lowered = name.lower()
    return (
        lowered in _FORBIDDEN_HEADERS
        or lowered in extra
        or lowered.startswith(_FORBIDDEN_HEADER_PREFIXES)
    )


def _safe_header_value(name: str, value: Any, extra: frozenset[str] = frozenset()) -> str | None:
    """Значение header-параметра или None, если имя/значение небезопасны (FIX(audit2-9))."""
    if not _HEADER_NAME_RE.match(name) or _is_forbidden_header(name, extra):
        return None
    text = str(value)
    if len(text) > 1024 or any(ch in text for ch in "\r\n\x00"):
        return None
    return text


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
    legacy_audience_missing: bool = False,
    forbidden_headers: Sequence[str] = (),
) -> MetaTools:
    """Регистрирует три meta-tools на экземпляре FastMCP.

    Декоратор вызываем явно (``mcp.tool(...)(fn)``), чтобы сохранить ссылки
    на исходные функции для MetaTools: в fastmcp 2.14+ декоратор возвращает
    FunctionTool, а не fn.

    FIX(N2): ``legacy_audience_missing=True`` — token exchange настроен, но
    legacy-сервису не назначена audience. invoke_operation fail closed
    (actionable error-dict), а не тихий анонимный вызов. search/describe
    (read-only метаданные) продолжают работать.
    """
    extra_forbidden = frozenset(h.lower() for h in forbidden_headers)  # FIX(audit4-4)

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

        # FIX(N2): fail closed — token exchange настроен, но legacy-сервису не
        # назначена audience. Не делаем анонимный вызов: возвращаем actionable
        # error-dict (деградация явная, а не тихий passthrough).
        if legacy_audience_missing:
            return {
                "error": "legacy_audience_missing",
                "message": (
                    "Legacy-сервису не назначена audience: token exchange настроен, "
                    "но MCP_LEGACY_AUDIENCE не задан — вызов невозможен."
                ),
                "hint": (
                    "Задайте MCP_LEGACY_AUDIENCE (aud обменного токена legacy-сервиса) "
                    "и при необходимости MCP_LEGACY_SCOPES_READ/_WRITE."
                ),
            }

        arguments = params or {}
        # FIX(audit2-9): параметры ключуются парой (in, name). Одноимённые параметры
        # разных расположений адресуются как "path.id"/"query.id"; голое имя при
        # неоднозначности — ошибка (раньше значения молча склеивались).
        entries = [p for p in op.parameters if isinstance(p, dict) and "name" in p]
        names_count: dict[str, int] = {}
        for entry in entries:
            names_count[str(entry["name"])] = names_count.get(str(entry["name"]), 0) + 1

        def _arg_key(p: dict[str, Any]) -> str | None:
            """Ключ аргумента для параметра p (None — не передан)."""
            name = str(p["name"])
            qualified = f"{p.get('in')}.{name}"
            if qualified in arguments:
                return qualified
            if names_count[name] == 1 and name in arguments:
                return name
            return None

        ambiguous = sorted(n for n, c in names_count.items() if c > 1 and n in arguments)
        if ambiguous:
            return {
                "error": "ambiguous_parameter",
                "message": (
                    f"Параметры {', '.join(ambiguous)} объявлены в нескольких местах; "
                    "укажите расположение: 'path.<имя>', 'query.<имя>', 'header.<имя>'."
                ),
                "example_request": _example_request(op),
            }
        qualified_keys = {f"{p.get('in')}.{p['name']}" for p in entries}
        unique_names = {n for n, c in names_count.items() if c == 1}

        # Валидация обязательных path-параметров до похода в сеть.
        missing = [
            str(p["name"])
            for p in entries
            if p.get("in") == "path" and bool(p.get("required", True)) and _arg_key(p) is None
        ]
        if missing:
            return {
                "error": "missing_path_params",
                "message": f"Не переданы обязательные path-параметры: {', '.join(missing)}.",
                "example_request": _example_request(op),
            }

        url = op.path
        query_params: dict[str, Any] = {}
        header_params: dict[str, str] = {}
        for p in entries:
            key = _arg_key(p)
            if key is None:
                continue
            name = str(p["name"])
            location = p.get("in")
            if location == "path":
                # FIX(N4): кодируем значение path-параметра (quote, safe=""),
                # чтобы ../, ?, #, пробел и т.п. не меняли путь/query/fragment.
                # FIX(S3): ещё и отклоняем "." / ".." (httpx схлопывает dot-segments).
                try:
                    encoded = encode_path_param(arguments[key])
                except InvalidPathParamError as exc:
                    return {
                        "error": "invalid_path_param",
                        "message": f"Параметр {name!r}: {exc}",
                    }
                url = url.replace("{" + name + "}", encoded)
            elif location == "query":
                query_params[name] = arguments[key]
            elif location == "header":
                # FIX(audit2-9): header-параметры раньше молча отбрасывались.
                header_value = _safe_header_value(name, arguments[key], extra_forbidden)
                if header_value is None:
                    return {
                        "error": "invalid_header_param",
                        "message": f"Параметр {name!r} (header): недопустимое имя или значение.",
                    }
                header_params[name] = header_value
            else:
                return {
                    "error": "unsupported_parameter_location",
                    "message": f"Параметр {name!r}: расположение {location!r} не поддерживается.",
                }

        # FIX(N4): после подстановки не должно остаться незаменённых {placeholder}.
        if _PLACEHOLDER_RE.search(url):
            return {
                "error": "unresolved_path_params",
                "message": f"В пути остались незаменённые параметры: {url}",
                "example_request": _example_request(op),
            }

        # FIX(B2): обязательные query-параметры проверяются до похода в сеть.
        missing_query = [
            str(p["name"])
            for p in entries
            if p.get("in") == "query" and p.get("required") is True and _arg_key(p) is None
        ]
        if missing_query:
            return {
                "error": "missing_required_params",
                "message": f"Не переданы обязательные query-параметры: {', '.join(missing_query)}.",
                "example_request": _example_request(op),
            }

        body: Any = None
        leftover = {k: v for k, v in arguments.items() if k not in unique_names | qualified_keys}
        missing_headers = [
            str(p["name"])
            for p in entries
            if p.get("in") == "header" and p.get("required") is True and _arg_key(p) is None
        ]
        if missing_headers:
            return {
                "error": "missing_required_params",
                "message": (
                    f"Не переданы обязательные header-параметры: {', '.join(missing_headers)}."
                ),
                "example_request": _example_request(op),
            }
        if op.request_body is None:
            # FIX(B2): раньше неизвестные аргументы молча отбрасывались, и опечатка
            # в имени фильтра давала вызов без фильтра.
            if leftover:
                return {
                    "error": "unknown_arguments",
                    "message": (
                        f"Неизвестные аргументы для {op.operation_id}: "
                        f"{', '.join(sorted(leftover))}."
                    ),
                    "example_request": _example_request(op),
                }
        else:
            schema = _first_schema(op.request_body) or {}
            if schema.get("type") == "array" and "body" in leftover:
                # FIX(B2): тело-массив передаётся целиком под ключом "body".
                body = leftover["body"]
            elif leftover:
                body = leftover
            elif op.request_body.get("required") is True:
                # FIX(B2): обязательное тело без полей — отправляем {} (а не без тела).
                body = {}

        try:
            response = await request_limited(
                client,
                op.method,
                url,
                params=query_params or None,
                json=body,
                headers=header_params or None,
            )
        except httpx.HTTPError as exc:
            return {"error": "request_failed", "message": f"Сбой запроса: {exc}"}

        # FIX(N10): тело больше лимита не парсим/не возвращаем целиком.
        body_text, body_truncated = read_limited_body(response)

        if response.status_code >= 400:
            example = json.dumps(_example_request(op), ensure_ascii=False)
            error = format_http_error(
                response.status_code,
                body=body_text,
                headers=dict(response.headers),
                hint=f"Пример корректного вызова: {example}",
                max_chars=max_chars,
            )
            if body_truncated:
                error["truncated"] = True
            return error

        # FIX(N13): page_limit клампим в 1..100; None обрабатываем явно (не через
        # `or`, иначе page_limit=0 молча подменялся бы дефолтом).
        effective_limit = (
            limit if page_limit is None else clamp(page_limit, _PAGE_LIMIT_MIN, _PAGE_LIMIT_MAX)
        )

        # FIX(N10): огромное success-тело не парсим целиком — обрезаем с флагом.
        if body_truncated:
            shaped: dict[str, Any] = {
                "content": body_text[:max_chars],
                "truncated": True,
                "hint": "Ответ слишком большой — показан обрезанный фрагмент.",
            }
        else:
            try:
                payload: Any = response.json()
            except ValueError:
                payload = response.text
            shaped = shape_payload(
                payload,
                limit=effective_limit,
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
            "fields — проекция полей ответа (через запятую), page_limit — размер страницы "
            f"списка (клампится в {_PAGE_LIMIT_MIN}..{_PAGE_LIMIT_MAX})."
        ),
    )(invoke_operation_tool)

    return MetaTools(
        search=search_operations_tool,
        describe=describe_operation_tool,
        invoke=invoke_operation_tool,
    )
