"""Небольшие общие утилиты (без зависимостей).

FIX(N13): общий ``clamp`` вынесен из billing_tools, чтобы meta-tools и
billing-tools использовали одну реализацию границ page_limit/limit.
"""


def clamp(value: int, low: int = 1, high: int = 100) -> int:
    """Ограничивает целое ``value`` диапазоном ``[low, high]`` включительно."""
    return max(low, min(high, value))
