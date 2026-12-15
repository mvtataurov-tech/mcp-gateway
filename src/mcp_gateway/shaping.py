"""Шейпер ответов и форматтер HTTP-ошибок (кастом поверх httpx).

Шейпер:
  * списки: default limit=20, при обрезке truncated=true + hint;
  * кап ~4000 токенов (~16000 символов) на сериализованный ответ;
  * параметр fields для проекции полей (верхний уровень и элементы списков).

Ошибки: 422 → читаемый текст с примером; 401/403 → понятное сообщение;
404 → not_found с подсказкой; 5xx → retry_after из заголовка Retry-After.
"""

import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

DEFAULT_LIST_LIMIT = 20
# ~4000 токенов при грубой оценке «1 токен ≈ 4 символа».
DEFAULT_MAX_CHARS = 16000
# FIX(N10): тело ответа больше этого лимита не парсим/не возвращаем целиком.
MAX_BODY_BYTES = 1_000_000  # 1 МБ


def project_fields(obj: Any, fields: Sequence[str]) -> Any:
    """Оставляет только указанные ключи (рекурсивно для элементов списков)."""
    wanted = set(fields)
    if isinstance(obj, Mapping):
        return {key: value for key, value in obj.items() if key in wanted}
    if isinstance(obj, list):
        return [project_fields(item, fields) for item in obj]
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

    # FIX(N18): hint добавляем ДО проверки капа — иначе при переполнении капа
    # подсказка о truncation списка терялась (возвращался только char-cap hint).
    if hint:
        result["hint"] = hint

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


def _cap_detail(detail: Any, cap: int) -> tuple[Any, bool]:
    """FIX(N10): сериализуем server_detail и обрезаем до капа; флаг truncation."""
    if detail is None:
        return None, False
    serialized = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    if len(serialized) <= cap:
        return detail, False
    return serialized[:cap], True


def _parse_retry_after(raw: str | None) -> int | None:
    """FIX(N15): Retry-After в секундах ИЛИ HTTP-date (RFC 7231) → секунды до даты."""
    if not raw:
        return None
    value = raw.strip()
    if value.isdigit():
        return int(value)
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0, int(dt.timestamp() - time.time()))


def format_http_error(
    status_code: int,
    *,
    body: str = "",
    headers: Mapping[str, str] | None = None,
    hint: str = "",
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Превращает HTTP-ошибку бэкенда в понятный агенту dict.

    FIX(N10): кап max_chars применяется и к error-пути — server_detail
    сериализуется и обрезается (до max_chars // 4), при обрезке truncated=true.
    """
    hdrs = {str(k).lower(): v for k, v in (headers or {}).items()}
    detail = _body_detail(body)
    detail, detail_truncated = _cap_detail(detail, max(1, max_chars // 4))

    error: dict[str, Any]
    if status_code == 422:
        error = {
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
    elif status_code in (401, 403):
        error = {
            "error": "unauthorized" if status_code == 401 else "forbidden",
            "status_code": status_code,
            "message": (
                "Нет или не подошёл токен доступа. Передайте Bearer-токен с нужными "
                "scope и убедитесь, что он не истёк."
            ),
            "server_detail": detail,
        }
    elif status_code == 404:
        error = {
            "error": "not_found",
            "status_code": 404,
            "message": (
                "Ресурс не найден. Проверьте идентификатор (регистр, формат) или "
                "найдите сущность поисковым инструментом (find_customer_by_identifier)."
            ),
            "server_detail": detail,
        }
    elif status_code >= 500:
        error = {
            "error": "upstream_error",
            "status_code": status_code,
            "message": f"Внутренний сервис вернул HTTP {status_code}. Повторите запрос позже.",
            "retry_after_seconds": _parse_retry_after(hdrs.get("retry-after")),
            "server_detail": detail,
        }
    else:
        error = {
            "error": "http_error",
            "status_code": status_code,
            "message": f"Ошибка HTTP {status_code}.",
            "server_detail": detail,
        }

    if detail_truncated:
        error["truncated"] = True
    return error


def read_limited_body(response: Any, max_bytes: int = MAX_BODY_BYTES) -> tuple[str, bool]:
    """FIX(N10): тело больше лимита не отдаём целиком — обрезаем, флаг truncation.

    Проверяем размер по ``content`` (байты); duck-typed, чтобы работать и с
    заглушками. Возвращает (текст, был_ли_обрезан).
    """
    content = getattr(response, "content", None)
    if isinstance(content, (bytes, bytearray)) and len(content) > max_bytes:
        return bytes(content[:max_bytes]).decode("utf-8", errors="replace"), True
    return str(getattr(response, "text", "") or ""), False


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
    body_text, body_truncated = read_limited_body(response)
    if status >= 400:
        error = format_http_error(
            status,
            body=body_text,
            headers=dict(getattr(response, "headers", {}) or {}),
            max_chars=max_chars,
        )
        if body_truncated:
            error["truncated"] = True
        return error
    # FIX(N10): огромное success-тело не парсим целиком — обрезаем с флагом.
    if body_truncated:
        return {
            "content": body_text[:max_chars],
            "truncated": True,
            "hint": (
                f"Ответ больше {MAX_BODY_BYTES} байт — показан обрезанный фрагмент. "
                "Передайте fields или уменьшите limit."
            ),
        }
    try:
        payload: Any = response.json()
    except ValueError:
        payload = getattr(response, "text", None)
    return shape_payload(payload, limit=limit, max_chars=max_chars, fields=fields)
