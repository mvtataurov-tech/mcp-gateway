"""load_service_policies: YAML-политики, дефолты и валидация."""

from pathlib import Path

import pytest

from mcp_gateway.service_policy import load_service_policies

SERVICES_YAML = """
services:
  - name: orders
    base_url: http://orders.internal/
    audience: orders-api
    spec_path: ./specs/orders.yaml
    scopes_read: [orders.read]
    scopes_write: [orders.write, orders.refund]
    timeout: 15.0
    max_retries: 3
"""


def _write(tmp_path: Path, content: str) -> str:
    path = tmp_path / "services.yaml"
    path.write_text(content, encoding="utf-8")
    return str(path)


def test_load_full_policy(tmp_path: Path) -> None:
    policies = load_service_policies(_write(tmp_path, SERVICES_YAML))
    assert len(policies) == 1
    policy = policies[0]
    assert policy.name == "orders"
    assert policy.base_url == "http://orders.internal"  # trailing slash срезан
    assert policy.audience == "orders-api"
    assert policy.scopes_read == ("orders.read",)
    assert policy.scopes_write == ("orders.write", "orders.refund")
    assert policy.timeout == 15.0
    assert policy.max_retries == 3
    # Дефолты устойчивости.
    assert policy.cb_failure_threshold == 5
    assert policy.cb_recovery_seconds == 30.0


def test_scopes_for_method(tmp_path: Path) -> None:
    # FIX: tmp_path использовался без параметра-фикстуры → NameError (F821).
    policies = load_service_policies(_write(tmp_path, SERVICES_YAML))
    policy = policies[0]
    assert policy.scopes_for_method("GET") == ("orders.read",)
    assert policy.scopes_for_method("head") == ("orders.read",)
    assert policy.scopes_for_method("POST") == ("orders.write", "orders.refund")


def test_no_path_returns_empty() -> None:
    assert load_service_policies(None) == []


def test_missing_required_field(tmp_path: Path) -> None:
    content = "services:\n  - name: orders\n    base_url: http://x\n"
    with pytest.raises(ValueError, match="audience"):
        load_service_policies(_write(tmp_path, content))


def test_duplicate_names_rejected(tmp_path: Path) -> None:
    content = (
        "services:\n"
        "  - {name: orders, base_url: 'http://a', audience: a}\n"
        "  - {name: orders, base_url: 'http://b', audience: b}\n"
    )
    with pytest.raises(ValueError, match="Дублирующееся"):
        load_service_policies(_write(tmp_path, content))


def test_no_services_list(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="services"):
        load_service_policies(_write(tmp_path, "foo: bar\n"))
