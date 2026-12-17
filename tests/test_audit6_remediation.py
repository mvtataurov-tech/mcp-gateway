"""Тесты исправлений шестого аудита."""

import asyncio
import time
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import FastMCP

from mcp_gateway.index import OperationInfo, search_operations
from mcp_gateway.meta_tools import register_meta_tools
from mcp_gateway.server import _MaxBodyMiddleware
from mcp_gateway.shaping import MAX_RETRY_AFTER_SECONDS, _parse_retry_after, format_http_error


def _ops(n: int = 300) -> list[OperationInfo]:
    return [
        OperationInfo(
            operation_id=f"getThing{i}",
            method="GET",
            path=f"/things/{i}",
            summary="get a thing",
            description="returns a thing " * 20,
            tags=("a",),
            parameters=(),
            request_body=None,
            responses=("200",),
        )
        for i in range(n)
    ]


def test_search_long_query_is_fast() -> None:
    started = time.monotonic()
    search_operations(_ops(), " ".join(["a"] * 100_000))
    assert time.monotonic() - started < 1.0


def test_search_dedups_and_caps_words() -> None:
    assert search_operations(_ops(5), "thing " * 50)  # дубли не мешают найти операции


async def test_meta_search_rejects_long_query_and_does_not_block_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Детерминизм: реальный поиск по 300 операциям завершается быстрее, чем
    # ticker успевает получить управление, и тест флапал. Замедляем поиск в
    # потоке: если бы он шёл в event loop, ticker не получил бы ни одного тика.
    from mcp_gateway import meta_tools

    real_search = meta_tools._search_index

    def slow_search(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.2)
        return real_search(*args, **kwargs)

    monkeypatch.setattr(meta_tools, "_search_index", slow_search)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    tools = register_meta_tools(FastMCP("t"), operations=_ops(), client=client)
    result = await tools.search("a" * 5000)
    assert result[0]["error"] == "invalid_argument"
    # обычный поиск работает в отдельном потоке: параллельная задача не голодает
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0)
            ticks += 1

    task = asyncio.create_task(ticker())
    found = await tools.search("thing")
    task.cancel()
    assert found
    assert ticks >= 5  # loop не блокировался на время поиска


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("30", 30),
        ("²", None),
        ("9" * 5000, None),
        ("99999999999", MAX_RETRY_AFTER_SECONDS),
        ("-5", None),
        ("", None),
        ("мусор", None),
    ],
)
def test_parse_retry_after_robust(raw: str, expected: int | None) -> None:
    assert _parse_retry_after(raw) == expected


def test_parse_retry_after_far_future_date_capped() -> None:
    value = _parse_retry_after("Fri, 31 Dec 9999 23:59:59 GMT")
    assert value == MAX_RETRY_AFTER_SECONDS


def test_format_http_error_survives_bad_retry_after() -> None:
    error = format_http_error(503, headers={"Retry-After": "²"})
    assert error["retry_after_seconds"] is None


def _app(max_bytes: int) -> TestClient:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request_body: dict[str, Any]) -> dict[str, int]:
        return {"keys": len(request_body)}

    app.add_middleware(_MaxBodyMiddleware, max_bytes=max_bytes)
    return TestClient(app)


def test_body_within_limit_passes() -> None:
    assert _app(1000).post("/echo", json={"a": 1}).status_code == 200


def test_body_over_content_length_rejected() -> None:
    response = _app(100).post("/echo", content=b"x" * 500)
    assert response.status_code == 413
    assert response.json() == {"error": "request_too_large"}


def test_chunked_body_over_limit_rejected() -> None:
    def gen() -> Any:
        for _ in range(10):
            yield b"x" * 50

    assert _app(100).post("/echo", content=gen()).status_code == 413


def test_zero_disables_limit() -> None:
    assert _app(0).post("/echo", json={"a": "x" * 5000}).status_code == 200
