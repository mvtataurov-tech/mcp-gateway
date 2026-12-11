"""Тесты препроцессора спеки: гигиена контекста, не починка схем."""

from typing import Any

from mcp_gateway.preprocess import (
    _TRUNCATION_MARKER,
    MAX_DESCRIPTION_LEN,
    MAX_ENUM_VALUES,
    preprocess_spec,
)


def test_long_description_truncated(fixture_spec: dict[str, Any]) -> None:
    original = fixture_spec["paths"]["/orders/search"]["get"]["description"]
    assert len(original) > MAX_DESCRIPTION_LEN  # фикстура действительно длинная

    cleaned = preprocess_spec(fixture_spec)
    desc = cleaned["paths"]["/orders/search"]["get"]["description"]
    assert isinstance(desc, str)
    assert desc.endswith(_TRUNCATION_MARKER)
    assert len(desc) <= MAX_DESCRIPTION_LEN + len(_TRUNCATION_MARKER)
    # Короткие description не трогаем.
    short = cleaned["paths"]["/users"]["get"]
    assert "description" not in short or len(short.get("description", "")) <= (
        MAX_DESCRIPTION_LEN + len(_TRUNCATION_MARKER)
    )


def test_enum_capped_to_50(fixture_spec: dict[str, Any]) -> None:
    params = fixture_spec["paths"]["/orders/search"]["get"]["parameters"]
    status_param = next(p for p in params if p["name"] == "status")
    assert len(status_param["schema"]["enum"]) > MAX_ENUM_VALUES

    cleaned = preprocess_spec(fixture_spec)
    cparams = cleaned["paths"]["/orders/search"]["get"]["parameters"]
    cstatus = next(p for p in cparams if p["name"] == "status")
    enum = cstatus["schema"]["enum"]
    assert len(enum) == MAX_ENUM_VALUES
    assert enum[0] == "status_01"


def test_x_extensions_removed(fixture_spec: dict[str, Any]) -> None:
    assert "x-internal-owner" in fixture_spec  # в исходнике есть

    cleaned = preprocess_spec(fixture_spec)
    assert "x-internal-owner" not in cleaned
    assert "x-audit" not in cleaned["paths"]["/users"]["get"]


def test_structure_preserved(fixture_spec: dict[str, Any]) -> None:
    """Препроцессор не ломает структуру: paths, $ref и типы на месте."""
    cleaned = preprocess_spec(fixture_spec)
    assert set(cleaned["paths"]) == set(fixture_spec["paths"])
    # $ref НЕ инлайним — fastmcp резолвит их сам.
    user_ref = cleaned["components"]["schemas"]["User"]
    assert user_ref["properties"]["id"]["type"] == "string"
    array_schema = cleaned["paths"]["/users"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert array_schema["type"] == "array"
