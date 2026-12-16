"""Загрузка OpenAPI-спеки из локального файла или по URL (yaml/json).

Это единственное место, где мы трожаем источник спеки: дальше в конвейер
dict уходит как есть — парсинг/резолв $ref делает fastmcp.

FIX(async-spec): load_spec — корутина на httpx.AsyncClient. Синхронный
httpx.get(...) блокировал ВЕСЬ event loop gateway'а на время загрузки спеки
по URL: медленный или подвисший spec-сервер замораживал бы все параллельные
запросы, /health и /ready включительно (DoS-уязвимость на старте/пересборке).
"""

import asyncio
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


# FIX(audit4-1): YAML-алиасы позволяют уместить в сотни байт документ, который при
# обходе «разворачивается» в миллиарды узлов (billion laughs). Лимит считается по
# РАЗВЁРНУТОМУ размеру (с мемоизацией по id — обход линейный) и по глубине.
MAX_SPEC_NODES = 1_000_000
MAX_SPEC_DEPTH = 64


def check_spec_complexity(data: Any, source: str = "<spec>") -> None:
    """Отклонить спеку с циклами, чрезмерной глубиной или раздутым развёрнутым размером."""
    sizes: dict[int, int] = {}
    in_progress: set[int] = set()

    def walk(node: Any, depth: int) -> int:
        if not isinstance(node, (dict, list)):
            return 1
        ident = id(node)
        if ident in in_progress:
            raise ValueError(f"Спека {source}: циклическая ссылка (YAML-алиас)")
        if ident in sizes:
            return sizes[ident]
        if depth > MAX_SPEC_DEPTH:
            raise ValueError(f"Спека {source}: глубина вложенности больше {MAX_SPEC_DEPTH}")
        in_progress.add(ident)
        children = node.values() if isinstance(node, dict) else node
        total = 1
        for child in children:
            total += walk(child, depth + 1)
            if total > MAX_SPEC_NODES:
                raise ValueError(
                    f"Спека {source}: развёрнутый размер больше {MAX_SPEC_NODES} узлов "
                    "(возможна YAML-бомба)"
                )
        in_progress.discard(ident)
        sizes[ident] = total
        return total

    walk(data, 0)


async def fetch_spec_text(url: str, timeout: float, *, retries: int = 0) -> str:
    """Скачать спеку по URL стримом с остановкой при превышении MAX_SPEC_BYTES (FIX(audit4-2)).

    Размер проверяется по мере чтения, а не после загрузки всего тела в память.
    ``retries`` — число повторов при транспортных ошибках (простой backoff).
    """
    attempt = 0
    while True:
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                if not hasattr(client, "stream"):
                    # Упрощённые клиенты (подмена в тестах) без стрима: обычный GET.
                    response = await client.get(url)
                    response.raise_for_status()
                    _reject_oversized(len(response.content), url)
                    return response.text
                async with client.stream("GET", url) as streamed:
                    streamed.raise_for_status()
                    declared = streamed.headers.get("content-length")
                    if declared and declared.isdigit():
                        _reject_oversized(int(declared), url)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in streamed.aiter_bytes():
                        total += len(chunk)
                        _reject_oversized(total, url)
                        chunks.append(chunk)
                    encoding = streamed.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")
        except httpx.TransportError:
            if attempt >= retries:
                raise
            await asyncio.sleep(0.5 * (2**attempt))
            attempt += 1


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
        # FIX(audit4-2): стрим с лимитом размера (раньше — полная загрузка в память).
        raw = await fetch_spec_text(source, settings.request_timeout)
    else:
        raise ValueError("Не задан ни MCP_OPENAPI_SPEC_PATH, ни MCP_OPENAPI_SPEC_URL")

    logger.info("Загружена OpenAPI-спека из %s", source)
    return parse_spec(raw, name=source)


def parse_spec(raw: str, *, name: str = "") -> dict[str, Any]:
    """Разбирает yaml/json-строку спеки в dict.

    JSON — подмножество YAML, поэтому для .json используем json.loads,
    остальное (yaml/yml/без расширения) отдаём yaml.safe_load.
    """
    # FIX(audit5-2): глубоко вложенный документ роняет парсер RecursionError'ом —
    # приводим к ValueError, как остальные ошибки разбора спеки.
    try:
        if name.endswith(".json"):
            data: Any = json.loads(raw)
        else:
            import yaml  # ленивый импорт: нужен только при загрузке спеки

            data = yaml.safe_load(raw)
    except RecursionError as exc:
        raise ValueError(f"Спека {name or '<spec>'} вложена слишком глубоко") from exc

    if not isinstance(data, dict):
        raise TypeError(f"Спека {name or '<spec>'} разобрана не в mapping")
    check_spec_complexity(data, name or "<spec>")  # FIX(audit4-1)
    return data
