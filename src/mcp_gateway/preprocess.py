"""Тонкий препроцессор OpenAPI-спеки: гигиена контекста, а не починка схем.

Делает ТОЛЬКО три вещи:
  * обрезает description длиннее 500 символов;
  * обрезает enum длиннее 50 значений;
  * убирает x-* расширения (их читает человек, а не агент).

$ref НЕ инлайним и allOf НЕ схлопываем — это делает fastmcp/pydantic.
Добавим кастомное только если клиент реально сломается на конкретной спеке.
"""

from typing import Any

MAX_DESCRIPTION_LEN = 500
MAX_ENUM_VALUES = 50
_TRUNCATION_MARKER = "...[truncated]"


def preprocess_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Возвращает копию спеки с обрезанными description/enum и без x-* ключей."""
    cleaned = _clean(spec)
    return cleaned if isinstance(cleaned, dict) else spec


def _clean(node: Any) -> Any:
    if isinstance(node, dict):
        result: dict[str, Any] = {}
        for key, value in node.items():
            # x-* расширения (x-internal-owner, x-audit, ...) — мусор для LLM.
            if isinstance(key, str) and key.startswith("x-"):
                continue
            if (
                key == "description"
                and isinstance(value, str)
                and len(value) > MAX_DESCRIPTION_LEN
            ):
                result[key] = value[:MAX_DESCRIPTION_LEN].rstrip() + _TRUNCATION_MARKER
            elif key == "enum" and isinstance(value, list) and len(value) > MAX_ENUM_VALUES:
                # enum остаётся валидным списком значений — просто короче.
                result[key] = value[:MAX_ENUM_VALUES]
            else:
                result[key] = _clean(value)
        return result
    if isinstance(node, list):
        return [_clean(item) for item in node]
    return node
