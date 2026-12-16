"""Запрещённые для header-параметров заголовки (общие для meta-tools и сгенерированных tools).

FIX(audit5-1): список вынесен из meta_tools, чтобы preprocess_spec убирал такие
параметры из спеки — иначе сгенерированные fastmcp инструменты принимали бы
``X-User-Id``/``X-Forwarded-For`` от вызывающего и передавали downstream.
"""

from __future__ import annotations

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
