"""Небольшие общие утилиты (без зависимостей).

FIX(N13): общий ``clamp`` вынесен из billing_tools, чтобы meta-tools и
billing-tools использовали одну реализацию границ page_limit/limit.
"""


def clamp(value: int, low: int = 1, high: int = 100) -> int:
    """Ограничивает целое ``value`` диапазоном ``[low, high]`` включительно."""
    return max(low, min(high, value))


class InvalidPathParamError(ValueError):
    """Значение path-параметра недопустимо (FIX(S3))."""


def encode_path_param(value: object) -> str:
    """Безопасная подстановка значения в сегмент пути (FIX(S3)).

    ``urllib.parse.quote(..., safe="")`` кодирует ``/``, ``?``, ``#``, но НЕ
    кодирует точки, а httpx схлопывает dot-segments: id=".." превращал
    ``/customers/{id}/orders`` в ``/orders`` (подмена эндпоинта в обход
    белого списка операций). Отклоняем ``.``/``..``/пустое значение и
    управляющие символы; остальное кодируется по RFC 3986.
    """
    from urllib.parse import quote

    text = str(value)
    if text in ("", ".", ".."):
        raise InvalidPathParamError(
            f"Недопустимое значение path-параметра: {text!r} (пусто, '.' и '..' запрещены)"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvalidPathParamError("Path-параметр содержит управляющие символы")
    return quote(text, safe="")
