"""Тесты шейпера ответов и форматтера ошибок."""

from typing import Any

from mcp_gateway.shaping import (
    format_http_error,
    project_fields,
    shape_payload,
)


def _users(n: int) -> list[dict[str, Any]]:
    return [
        {"id": str(i), "name": f"user-{i}", "email": f"u{i}@example.com", "role": "x"}
        for i in range(n)
    ]


# --- shape_payload --------------------------------------------------------


def test_list_default_limit_20() -> None:
    shaped = shape_payload(_users(50))
    assert len(shaped["items"]) == 20
    assert shaped["total"] == 50
    assert shaped["truncated"] is True
    assert "hint" in shaped


def test_list_within_limit_not_truncated() -> None:
    shaped = shape_payload(_users(10))
    assert len(shaped["items"]) == 10
    assert shaped["total"] == 10
    assert shaped["truncated"] is False
    assert "hint" not in shaped


def test_custom_limit() -> None:
    shaped = shape_payload(_users(50), limit=5)
    assert len(shaped["items"]) == 5
    assert shaped["total"] == 50


def test_char_cap_truncates_with_hint() -> None:
    payload = {"blob": "x" * 5000}
    shaped = shape_payload(payload, max_chars=100)
    assert shaped["truncated"] is True
    assert len(shaped["content"]) == 100
    assert "обрезан" in shaped["hint"]
    assert "fields" in shaped["hint"]


def test_fields_projection_top_level() -> None:
    payload = {"id": "1", "name": "a", "secret": "s"}
    shaped = shape_payload(payload, fields=["id", "name"])
    assert shaped == {"id": "1", "name": "a"}


def test_fields_projection_inside_list_items() -> None:
    shaped = shape_payload(_users(3), fields=["id", "name"])
    assert all(set(item) == {"id", "name"} for item in shaped["items"])


def test_scalar_payload_wrapped() -> None:
    assert shape_payload("ok") == {"result": "ok"}


# --- project_fields ---------------------------------------------------------


def test_project_fields_non_container_passthrough() -> None:
    assert project_fields(42, ["id"]) == 42


# --- format_http_error ------------------------------------------------------


def test_error_422_with_detail() -> None:
    err = format_http_error(
        422,
        body='{"detail": [{"loc": ["body", "email"], "msg": "invalid"}]}',
        hint="Пример корректного вызова: {...}",
    )
    assert err["error"] == "validation_failed"
    assert err["status_code"] == 422
    assert err["server_detail"][0]["msg"] == "invalid"
    assert "Пример" in err["hint"]


def test_error_422_plain_text_body() -> None:
    err = format_http_error(422, body="Unprocessable Entity")
    assert err["error"] == "validation_failed"
    assert err["server_detail"] == "Unprocessable Entity"


def test_error_401_and_403() -> None:
    unauth = format_http_error(401)
    forb = format_http_error(403)
    assert unauth["error"] == "unauthorized"
    assert forb["error"] == "forbidden"
    assert "токен" in unauth["message"].lower()


def test_error_5xx_retry_after_header() -> None:
    err = format_http_error(503, headers={"Retry-After": "120"})
    assert err["error"] == "upstream_error"
    assert err["retry_after_seconds"] == 120


def test_error_5xx_without_retry_header() -> None:
    err = format_http_error(500)
    assert err["error"] == "upstream_error"
    assert err["retry_after_seconds"] is None


def test_error_generic() -> None:
    err = format_http_error(418)
    assert err["error"] == "http_error"
    assert err["status_code"] == 418
