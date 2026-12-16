"""Тесты исправлений восьмого аудита."""

from typing import Any

import pytest
from starlette.testclient import TestClient

from mcp_gateway.server import _MaxBodyMiddleware


def _recording_app(seen: list[bytes]) -> Any:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        seen.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app


def test_chunked_valid_prefix_with_oversized_tail_is_not_executed() -> None:
    seen: list[bytes] = []
    client = TestClient(_MaxBodyMiddleware(_recording_app(seen), max_bytes=20))  # type: ignore[arg-type]
    response = client.post("/x", content=iter([b'{"m":"tool"}', b" " * 30]))
    assert response.status_code == 413
    assert seen == []  # приложение не вызвано: побочных эффектов нет


def test_chunked_body_exactly_at_limit_passes_intact() -> None:
    seen: list[bytes] = []
    client = TestClient(_MaxBodyMiddleware(_recording_app(seen), max_bytes=20))  # type: ignore[arg-type]
    response = client.post("/x", content=iter([b"a" * 10, b"b" * 10]))
    assert response.status_code == 200
    assert seen == [b"a" * 10 + b"b" * 10]


def test_chunked_one_byte_over_limit_rejected() -> None:
    seen: list[bytes] = []
    client = TestClient(_MaxBodyMiddleware(_recording_app(seen), max_bytes=20))  # type: ignore[arg-type]
    response = client.post("/x", content=iter([b"a" * 10, b"b" * 11]))
    assert response.status_code == 413 and seen == []


def test_disconnect_while_buffering_does_not_call_app() -> None:
    import asyncio

    seen: list[bytes] = []
    out: list[Any] = []
    messages = iter(
        [
            {"type": "http.request", "body": b"abc", "more_body": True},
            {"type": "http.disconnect"},
        ]
    )

    async def receive() -> Any:
        return next(messages)

    async def send(message: Any) -> None:
        out.append(message)

    mw = _MaxBodyMiddleware(_recording_app(seen), max_bytes=20)
    asyncio.run(mw({"type": "http", "headers": []}, receive, send))
    assert seen == [] and out == []


def test_bodyless_get_without_content_length_passes() -> None:
    seen: list[bytes] = []
    client = TestClient(_MaxBodyMiddleware(_recording_app(seen), max_bytes=20))  # type: ignore[arg-type]
    assert client.get("/x").status_code == 200
    assert seen == [b""]


def test_streaming_overflow_logs_warning_once(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[bytes] = []
    client = TestClient(_MaxBodyMiddleware(_recording_app(seen), max_bytes=10))  # type: ignore[arg-type]
    with caplog.at_level("WARNING"):
        client.post("/x", content=iter([b"x" * 8, b"y" * 8]))
    assert len([r for r in caplog.records if "превысило лимит" in r.message]) == 1
    assert not [r for r in caplog.records if r.exc_info]
