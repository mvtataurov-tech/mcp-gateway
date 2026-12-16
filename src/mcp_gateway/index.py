"""Индекс эндпоинтов из спеки — простой обход spec["paths"].

Это НЕ парсер OpenAPI (схемы и $ref резолвит fastmcp), а плоский поисковый
индекс для meta-tools: operation_id, method, path, summary, tags.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any

from .route_maps import is_excluded_method, is_excluded_path

logger = logging.getLogger(__name__)

HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace"})


@dataclass(frozen=True)
class OperationInfo:
    """Плоская запись об одном эндпоинте спеки."""

    operation_id: str
    method: str
    path: str
    summary: str = ""
    description: str = ""
    tags: tuple[str, ...] = ()
    # Сырые OpenAPI-объекты параметров ({name, in, required, schema}).
    parameters: tuple[dict[str, Any], ...] = ()
    request_body: dict[str, Any] | None = None
    responses: tuple[str, ...] = ()


_MAX_REF_DEPTH = 8


def _resolve_ref(spec: dict[str, Any], node: Any) -> Any:
    """Разворачивает локальный ``$ref`` вида ``#/a/b/c`` (FIX(B2)).

    Только внутридокументные ссылки; глубина ограничена (защита от циклов
    ``A → B → A``). Нерезолвимая ссылка возвращается как есть — вызывающий
    код пропускает такой объект, не падая.
    """
    current = node
    for _ in range(_MAX_REF_DEPTH):
        if not (isinstance(current, dict) and isinstance(current.get("$ref"), str)):
            return current
        ref = current["$ref"]
        if not ref.startswith("#/"):
            return current
        target: Any = spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or part not in target:
                return current
            target = target[part]
        current = target
    return current


def _merge_parameters(
    spec: dict[str, Any], path_level: Any, op_level: Any
) -> tuple[dict[str, Any], ...]:
    """Параметры path item + операции (операция переопределяет по (name, in))."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for source in (path_level, op_level):
        if not isinstance(source, list):
            continue
        for raw in source:
            param = _resolve_ref(spec, raw)
            if not isinstance(param, dict) or "name" not in param:
                continue
            merged[(str(param["name"]), str(param.get("in", "")))] = param
    return tuple(merged.values())


def build_index(spec: dict[str, Any]) -> list[OperationInfo]:
    """Обходит spec["paths"] и строит плоский список операций.

    FIX(B2): учитываются ``parameters`` уровня path item и локальные ``$ref``
    параметров и requestBody; дубли operation_id логируются.
    """
    operations: list[OperationInfo] = []
    paths = spec.get("paths") or {}
    if not isinstance(paths, dict):
        return operations

    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        # FIX(N3): служебные пути (internal/admin/health) не попадают в индекс —
        # фильтр один раз при построении, поэтому search/describe/invoke закрыты.
        if is_excluded_path(path):
            continue
        for method, operation in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            # FIX(N3): DELETE/TRACE/OPTIONS не индексируются (длинный хвост
            # не-agent операций сохраняется — он и есть назначение meta-tools).
            if is_excluded_method(method):
                continue
            request_body = _resolve_ref(spec, operation.get("requestBody"))
            if isinstance(request_body, dict):
                content = request_body.get("content")
                if isinstance(content, dict):
                    request_body = {
                        **request_body,
                        "content": {
                            mt: (
                                {**media, "schema": _resolve_ref(spec, media.get("schema"))}
                                if isinstance(media, dict) and "schema" in media
                                else media
                            )
                            for mt, media in content.items()
                        },
                    }
            responses = operation.get("responses") or {}
            operations.append(
                OperationInfo(
                    operation_id=str(operation.get("operationId") or f"{method}_{path}"),
                    method=method.upper(),
                    path=path,
                    summary=str(operation.get("summary") or ""),
                    description=str(operation.get("description") or ""),
                    tags=tuple(str(tag) for tag in operation.get("tags") or ()),
                    parameters=_merge_parameters(
                        spec, item.get("parameters"), operation.get("parameters")
                    ),
                    request_body=request_body if isinstance(request_body, dict) else None,
                    responses=tuple(str(code) for code in responses),
                )
            )
    seen: set[str] = set()
    for op in operations:
        if op.operation_id in seen:
            logger.warning(
                "Дубликат operation_id %r (%s %s): invoke/describe используют первый",
                op.operation_id,
                op.method,
                op.path,
            )
        seen.add(op.operation_id)
    return operations


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^\w]+", text.lower()) if t]


MAX_QUERY_CHARS = 256
MAX_QUERY_WORDS = 10


def search_operations(
    operations: list[OperationInfo],
    query: str,
    *,
    service: str | None = None,
    limit: int = 10,
) -> list[OperationInfo]:
    """Поиск топ-N кандидатов по подстрокам с простым скорингом.

    ``service`` фильтрует по тегу или префиксу пути (``/orders`` → теги
    ``orders`` либо пути, начинающиеся с ``/orders``).
    """
    # FIX(audit6-1): запрос ограничен по длине и числу уникальных слов — иначе
    # синхронный поиск по 100 КБ слов блокировал event loop десятки секунд.
    q = query[:MAX_QUERY_CHARS].lower().strip()
    # FIX(B1): запрос разбивается на слова; операция подходит, если КАЖДОЕ слово
    # встречается хотя бы в одном поле (раньше целая фраза искалась как подстрока
    # и «get customer orders» ничего не находил). Цельная фраза даёт бонус.
    words = list(dict.fromkeys(_tokens(q)))[:MAX_QUERY_WORDS]
    svc = service.strip().lower().strip("/") if service else ""

    scored: list[tuple[int, OperationInfo]] = []
    for op in operations:
        if svc:
            first_segment = op.path.strip("/").split("/", 1)[0].lower()
            if svc not in {t.lower() for t in op.tags} and first_segment != svc:
                continue

        score = 0
        if words:
            fields = (
                (op.operation_id.lower(), 4),
                (op.summary.lower(), 3),
                (op.description.lower(), 2),
                (op.path.lower(), 1),
                (" ".join(op.tags).lower(), 1),
            )
            # operationId в camelCase/snake_case: добавляем разбитую версию.
            split_id = " ".join(_tokens(re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", op.operation_id)))
            matched_all = True
            for word in words:
                word_score = max(
                    (weight for text, weight in fields if word in text),
                    default=0,
                )
                if word_score == 0 and word in split_id:
                    word_score = 4
                if word_score == 0:
                    matched_all = False
                    break
                score += word_score
            if not matched_all:
                continue
            if q in op.operation_id.lower() or q in op.summary.lower():
                score += 2
        scored.append((score, op))

    scored.sort(key=lambda pair: (-pair[0], pair[1].operation_id))
    return [op for _, op in scored[:limit]]
