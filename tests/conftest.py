"""Shared fixtures/helpers for tests."""

from __future__ import annotations

import os

import httpx
import pytest
from freezegun import freeze_time

from core.config import MCPServerConfig, Settings
from services.downstream_client import DownstreamClient

FS_SERVER = MCPServerConfig(name="fs", url="http://fs-mcp.internal/mcp")
GIT_SERVER = MCPServerConfig(name="git", url="http://git-mcp.internal/mcp")
DB_SERVER = MCPServerConfig(name="db", url="http://db-mcp.internal/mcp")


def make_settings(**overrides) -> Settings:
    defaults: dict = {
        "mcp_servers": [FS_SERVER, GIT_SERVER],
        "log_level": "WARNING",
        # week 7: gateway-level tests from weeks 1-3 post without a bearer token;
        # auth-specific suites (test_auth / test_token_exchange) opt in explicitly.
        "auth_enabled": False,
        # week 11: the tool registry cache is OFF by default for gateway-level
        # tests — suites exercising it inject app.state.tool_cache explicitly or
        # enable the flag via overrides (production default remains True).
        "tool_cache_enabled": False,
    }
    return Settings(**{**defaults, **overrides})


def redis_connection_url(container) -> str:
    """Redis URL testcontainers-контейнера (в новых версиях get_connection_url удалён)."""
    return f"redis://{container.get_container_host_ip()}:{container.get_exposed_port(6379)}"


async def _noop_sleep(delay: float) -> None:
    """No-op sleeper so retry backoff never costs real time in tests."""


def _top_rng(lo: float, hi: float) -> float:
    """Deterministic full-jitter rng returning the cap (stable assertions)."""
    return hi


def make_client(handler, settings: Settings | None = None, **client_kwargs) -> DownstreamClient:
    """DownstreamClient wired to an httpx.MockTransport for deterministic tests.

    Retry backoff is neutralized by default (no-op sleep, cap-returning rng);
    override via ``sleep=`` / ``rng=`` kwargs when testing the policy itself.
    """
    client_kwargs.setdefault("sleep", _noop_sleep)
    client_kwargs.setdefault("rng", _top_rng)
    return DownstreamClient(
        settings or make_settings(),
        transport=httpx.MockTransport(handler),
        **client_kwargs,
    )


# --- E2E gating ------------------------------------------------------------------
# Тесты с маркером ``e2e`` (tests/e2e/) требуют Docker/testcontainers и в обычном
# прогоне pytest пропускаются. Включается флагом --run-e2e или MCP_GW_RUN_E2E=1
# (см. `make test-e2e` и .github/workflows/ci.yml).


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run multi-pod E2E scenario (testcontainers; requires Docker)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-e2e") or os.environ.get("MCP_GW_RUN_E2E") == "1":
        return
    skip_e2e = pytest.mark.skip(reason="E2E: запустите `make test-e2e` (или --run-e2e)")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)


@pytest.fixture
def freezer():
    """Frozen wall clock (``freezer.move_to`` / ``freezer.tick``)."""
    with freeze_time() as frozen:
        yield frozen
