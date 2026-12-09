"""Общие фикстуры: тестовая OpenAPI-спека и путь к ней."""

from pathlib import Path
from typing import Any

import pytest
import yaml

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SPEC_PATH = FIXTURES_DIR / "gateway_spec.yaml"


@pytest.fixture
def fixture_spec() -> dict[str, Any]:
    """Тестовая спека внутренних сервисов (yaml)."""
    raw = SPEC_PATH.read_text(encoding="utf-8")
    spec: dict[str, Any] = yaml.safe_load(raw)
    return spec
