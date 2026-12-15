"""Индекс эндпоинтов из спеки — простой обход spec["paths"].

Это НЕ парсер OpenAPI (схемы и $ref резолвит fastmcp), а плоский поисковый
индекс для meta-tools: operation_id, method, path, summary, tags.
"""

from dataclasses import dataclass
from typing import Any

from .route_maps import is_excluded_method, is_excluded_path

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


def build_index(spec: dict[str, Any]) -> list[OperationInfo]:
    """Обходит spec["paths"] и строит плоский список операций."""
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
            request_body = operation.get("requestBody")
            responses = operation.get("responses") or {}
            operations.append(
                OperationInfo(
                    operation_id=str(operation.get("operationId") or f"{method}_{path}"),
                    method=method.upper(),
                    path=path,
                    summary=str(operation.get("summary") or ""),
                    description=str(operation.get("description") or ""),
                    tags=tuple(str(tag) for tag in operation.get("tags") or ()),
                    parameters=tuple(
                        p for p in operation.get("parameters") or () if isinstance(p, dict)
                    ),
                    request_body=request_body if isinstance(request_body, dict) else None,
                    responses=tuple(str(code) for code in responses),
                )
            )
    return operations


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
    q = query.lower().strip()
    svc = service.strip().lower() if service else ""

    scored: list[tuple[int, OperationInfo]] = []
    for op in operations:
        if svc and svc not in {t.lower() for t in op.tags} and not op.path.startswith(f"/{svc}"):
            continue

        score = 0
        if q:
            if q in op.operation_id.lower():
                score += 4
            if q in op.summary.lower():
                score += 3
            if q in op.description.lower():
                score += 2
            if q in op.path.lower():
                score += 1
            if any(q in tag.lower() for tag in op.tags):
                score += 1
            if score == 0:
                continue
        scored.append((score, op))

    scored.sort(key=lambda pair: (-pair[0], pair[1].operation_id))
    return [op for _, op in scored[:limit]]
