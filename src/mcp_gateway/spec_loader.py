"""Загрузка OpenAPI-спеки из локального файла или по URL (yaml/json).

Это единственное место, где мы трожаем источник спеки: дальше в конвейер
dict уходит как есть — парсинг/резолв $ref делает fastmcp.
"""

import json
import logging
from pathlib import Path
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


def load_spec(settings: Settings) -> dict[str, Any]:
    """Загружает спеку: файл (MCP_OPENAPI_SPEC_PATH) или URL (MCP_OPENAPI_SPEC_URL)."""
    if settings.openapi_spec_path:
        source = settings.openapi_spec_path
        raw = Path(source).read_text(encoding="utf-8")
    elif settings.openapi_spec_url:
        source = settings.openapi_spec_url
        response = httpx.get(source, timeout=settings.request_timeout)
        response.raise_for_status()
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
        raise ValueError(f"Спека {name or '<spec>'} разобрана не в mapping")
    return data
