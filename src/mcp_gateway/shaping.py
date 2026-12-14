"""Шейпер ответов и форматтер HTTP-ошибок (кастом поверх httpx).

Шейпер:
  * списки: default limit=20, при обрезке truncated=true + hint;
  * кап ~4000 токенов (~16000 символов) на сериализованный ответ;
  * параметр fields для проекции полей (верхний уровень и элементы списков).

Ошибки: 422 → читаемый текст с примером; 401/403 → понятное сообщение;
404 → not_found с подсказкой; 5xx → retry_after из заголовка Retry-After.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any

DEFAULT_LIST_LIMIT = 20
# ~4000 токенов при грубой оценке «1 токен ≈ 4 символа».
DEFAULT_MAX_CHARS = 16000


def project_fields(obj: Any, fields: Sequence[str]) -> Any:
    """Оставляет только указанные ключи (рекурсивно для элементов списков)."""
    wanted = set(fields)
    if isinstance(obj, Mapping):
        return {key: value for key, value in obj.items() if key in wanted}
    if isinstance(obj, list):
        return [project_fields(item, fields) for item in items] if False else [
            project_fields(item, fields) for item in obj
        ]
    return obj


def shape_payload(
    payload: Any,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
    fields: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Применяет проекцию полей, лимит списка и кап по символам.

    Возвращает всегда dict:
      * список  → {items, total, truncated[, hint]};
      * mapping → сам объект (или {result: ...} для скаляров);
     * переполнение капа → {content, truncated, hint} с обрезанной строкой.
    """
    data: Any = payload
    if fields:
        data = project_fields(data, fields)

    hint: str | None = None
    if isinstance(data, list):
        total = len(data)
        truncated = total > limit
        items: Any = data[:limit] if truncated else data
        result: dict[str, Any] = {"items": items, "total": total, "truncated": truncated}
        if truncated:
            hint = (
                f"Показаны первые {limit} из {total} элементов списка. "
                "Сузьте фильтр или используйте пагинацию."
            )
    elif isinstance(data, Mapping):
        result = dict(data)
    elif data is None:
        result = {}
    else:
        result = {"result": data}

    serialized = json.dumps(result, ensure_ascii=False)
    if len(serialized) > max_chars:
        return {
            "content": serialized[:max_chars],
            "truncated": True,
            "hint": (
                f"Ответ обрезан с {len(serialized)} до {max_chars} символов "
                f"(~{max_chars // 4} токенов). Передайте fields или уменьшите limit."
            ),
        }

    if hint:
        result["hint"] = hint
    return result


def _body_detail(body: str) -> Any:
    """Достаёт человекочитаемый detail из тела ошибки (json или текст)."""
    text = (body or "").strip()
    if not text:
        return None
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        return text[:500]
    if isinstance(parsed, Mapping):
        for key in ("detail", "message", "error"):
            if key in parsed:
                return parsed[key]
    return parsed


def format_http_error(
    status_code: int,
    *,
    body: str = "",
    headers: Mapping[str, str] | None = None,
    hint: str = "",
) -> dict[str, Any]:
    """Превращает HTTP-ошибку бэкенда в понятный агенту dict."""
    hdrs = {str(k).lower(): v for k, v in (headers or {}).items()}
    detail = _body_detail(body)

    if status_code == 422:
        error: dict[str, Any] = {
            "error": "validation_failed",
            "status_code": status_code,
            "message": (
                "Сервер отклонил параметры запроса (HTTP 422). Проверьте имена, типы "
                "и обязательность полей: ниже detail от сервера и пример корректного вызова."
            ),
            "server_detail": detail,
        }
        if hint:
            error["hint"] = hint
        return error

    if status_code in (401, 403):
        return {
            "error": "unauthorized" if status_code == 401 else "forbidden",
            "status_code": status_code,
            "message": (
                "Нет или не подошёл токен доступа. Передайте Bearer-токен с нужными "
                "scope и убедитесь, что он не истёк."
            ),
            "server_detail": detail,
        }

    if status_code == 404:
        return {
            "error": "not_found",
            "status_code": 404,
            "message": (
                "Ресурс не найден. Проверьте идентификатор (регистр, формат) или "
                "найдите сущность поисковым инструментом (find_customer_by_identifier)."
            ),
            "server_detail": detail,
        }

    if status_code >= 500:
        retry_raw = hdrs.get("retry-after")
        retry_after = int(retry_raw) if isinstance(retry_raw, str) and retry_raw.isdigit() else None
        return {
            "error": "upstream_error",
            "status_code": status_code,
            "message": f"Внутренний сервис вернул HTTP {status_code}. Повторите запрос позже.",
            "retry_after_seconds": retry_after,
            "server_detail": detail,
        }

    return {
        "error": "http_error",
        "status_code": status_code,
        "message": f"Ошибка HTTP {status_code}.",
        "server_detail": detail,
    }


def shape_response(
    response: Any,
    *,
    limit: int = DEFAULT_LIST_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
    fields: Sequence[str] | None = None,
) -> dict[str, Any]:
    """httpx.Response → shaped dict: ошибка (≥400) или спроецированный payload.

    Тип response — duck-typed (status_code/text/json/headers), чтобы модуль
    не тянул импорт httpx и тестировался заглушками.
    """
    status = int(getattr(response, "status_code", 200))
    if status >= 400:
        return format_http_error(
            status,
            body=str(getattr(response, "text", "") or ""),
            headers=dict(getattr(response, "headers", {}) or {}),
        )
    try:
        payload: Any = response.json()
    except ValueError:
        payload = getattr(response, "text", None)
    return shape_payload(payload, limit=limit, max_chars=max_chars, fields=fields)
