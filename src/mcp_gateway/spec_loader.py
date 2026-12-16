"""Загрузка OpenAPI-спеки из локального файла или по URL (yaml/json).

Это единственное место, где мы трожаем источник спеки: дальше в конвейер
dict уходит как есть — парсинг/резолв $ref делает fastmcp.

FIX(async-spec): load_spec — корутина на httpx.AsyncClient. Синхронный
httpx.get(...) блокировал ВЕСЬ event loop gateway'а на время загрузки спеки
по URL: медленный или подвисший spec-сервер замораживал бы все параллельные
запросы, /health и /ready включительно (DoS-уязвимость на старте/пересборке).
"""

import json
import logging
from pathlib import Path
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

# FIX(N20): лимит размера спеки (файл и URL) до парсинга — защита от OOM/зависания
# yaml-парсера на гигантском или вредоносном документе.
MAX_SPEC_BYTES = 10 * 1024 * 1024  # 10 МБ


def _reject_oversized(size: int, source: str) -> None:
    if size > MAX_SPEC_BYTES:
        raise ValueError(
            f"Спека {source} слишком большая: {size} байт > лимита {MAX_SPEC_BYTES} "
            f"({MAX_SPEC_BYTES // (1024 * 1024)} МБ)."
        )


async def load_spec(settings: Settings) -> dict[str, Any]:
    """Загружает спеку: файл (MCP_OPENAPI_SPEC_PATH) или URL (MCP_OPENAPI_SPEC_URL).

    FIX(async-spec): ``async def`` + httpx.AsyncClient вместо синхронного
    httpx.get — сетевое ожидание уступает управление event loop'у вместо
    блокировки всего gateway'а. Вызывающая сторона обязана await'нуть.
    """
    if settings.openapi_spec_path:
        source = settings.openapi_spec_path
        path = Path(source)
        # FIX(N20): размер файла проверяем до чтения/парсинга.
        _reject_oversized(path.stat().st_size, source)
        raw = path.read_text(encoding="utf-8")
    elif settings.openapi_spec_url:
        source = settings.openapi_spec_url
        # FIX(async-spec): async-загрузка по URL (AsyncClient вместо httpx.get).
        async with httpx.AsyncClient(timeout=settings.request_timeout) as client:
            response = await client.get(source)
        response.raise_for_status()
        # FIX(N20): размер тела URL проверяем до парсинга.
        _reject_oversized(len(response.content), source)
        raw = response.text
    else:
        raise ValueError("Не задан ни MCP_OPENAPI_SPEC_PATH, ни MCP_OPENAPI_SPEC_URL")

    logger.info("Загружена OpenAPI-спека из %s", source)
    return parse_spec(raw, name=source)


def parse_spec(raw: str, *, name: str = "") -> dict[str, Any]:
    """Разбирает yaml/json-строку спеки в dict.

    JSON — подмножество YAML, поэтому для .json используем json.loads,
    остальное (yaml/yml/без расширения) отдаём yaml.safe_load.
    """
    if name.endswith(".json"):
        data: Any = json.loads(raw)
    else:
        import yaml  # ленивый импорт: нужен только при загрузке спеки

        data = yaml.safe_load(raw)

    if not isinstance(data, dict):
        raise TypeError(f"Спека {name or '<spec>'} разобрана не в mapping")
    return data
