"""Тонкий препроцессор OpenAPI-спеки: гигиена контекста, а не починка схем.

Делает ТОЛЬКО три вещи:
  * обрезает description длиннее 500 символов;
  * обрезает enum длиннее 50 значений;
  * убирает x-* расширения (их читает человек, а не агент).

$ref НЕ инлайним и allOf НЕ схлопываем — это делает fastmcp/pydantic.
Добавим кастомное только если клиент реально сломается на конкретной спеке.
"""

from collections.abc import Iterable
from typing import Any

from .headers import _is_forbidden_header

MAX_DESCRIPTION_LEN = 500
MAX_ENUM_VALUES = 50
_TRUNCATION_MARKER = "...[truncated]"


def preprocess_spec(
    spec: dict[str, Any], *, forbidden_headers: Iterable[str] = ()
) -> dict[str, Any]:
    """Возвращает копию спеки с обрезанными description/enum и без x-* ключей.

    FIX(audit5-1): header-параметры с запрещёнными именами (``X-User-Id``,
    ``X-Forwarded-*``, ``Authorization`` ...) удаляются — сгенерированные
    инструменты не принимают их от вызывающего.
    """
    cleaned = _clean(spec, {})
    if not isinstance(cleaned, dict):
        return spec
    extra = frozenset(h.lower() for h in forbidden_headers)
    _strip_forbidden_header_params(cleaned, extra)
    return cleaned


def _is_bad_header_param(param: Any, extra: frozenset[str]) -> bool:
    return (
        isinstance(param, dict)
        and param.get("in") == "header"
        and isinstance(param.get("name"), str)
        and _is_forbidden_header(param["name"], extra)
    )


def _strip_forbidden_header_params(spec: dict[str, Any], extra: frozenset[str]) -> None:
    components = spec.get("components")
    bad_refs: set[str] = set()
    if isinstance(components, dict) and isinstance(components.get("parameters"), dict):
        for key, param in list(components["parameters"].items()):
            if _is_bad_header_param(param, extra):
                bad_refs.add(f"#/components/parameters/{key}")
                del components["parameters"][key]

    def _bad(param: Any) -> bool:
        if _is_bad_header_param(param, extra):
            return True
        return isinstance(param, dict) and param.get("$ref") in bad_refs

    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return
    seen: set[int] = set()
    for item in paths.values():
        if not isinstance(item, dict) or id(item) in seen:
            continue
        seen.add(id(item))
        nodes = [item] + [op for op in item.values() if isinstance(op, dict)]
        for node in nodes:
            params = node.get("parameters")
            if isinstance(params, list):
                node["parameters"] = [p for p in params if not _bad(p)]


def _clean(node: Any, memo: dict[int, Any]) -> Any:
    # FIX(audit4-1): общие объекты (YAML-алиасы) чистятся один раз — обход линеен.
    if isinstance(node, (dict, list)) and id(node) in memo:
        return memo[id(node)]
    if isinstance(node, dict):
        result: dict[str, Any] = {}
        for key, value in node.items():
            # x-* расширения (x-internal-owner, x-audit, ...) — мусор для LLM.
            if isinstance(key, str) and key.startswith("x-"):
                continue
            if key == "description" and isinstance(value, str) and len(value) > MAX_DESCRIPTION_LEN:
                result[key] = value[:MAX_DESCRIPTION_LEN].rstrip() + _TRUNCATION_MARKER
            elif key == "enum" and isinstance(value, list) and len(value) > MAX_ENUM_VALUES:
                # enum остаётся валидным списком значений — просто короче.
                result[key] = value[:MAX_ENUM_VALUES]
            else:
                result[key] = _clean(value, memo)
        memo[id(node)] = result
        return result
    if isinstance(node, list):
        cleaned_list = [_clean(item, memo) for item in node]
        memo[id(node)] = cleaned_list
        return cleaned_list
    return node
