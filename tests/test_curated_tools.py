"""Курированные tools billing (шаг 5): шейпинг, скрытые параметры,
ошибки в actionable-dict и изоляция пользователей."""

import inspect
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP

from mcp_gateway import executor as executor_module
from mcp_gateway.billing_tools import register_billing_tools
from mcp_gateway.executor import DownstreamExecutor
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import ServiceToken


@dataclass
class FakeAccess:
    """Дакл-тип AccessToken из fastmcp-контекста."""

    token: str = "user-token-A"
    client_id: str = "agent-1"
    scopes: list[str] = field(default_factory=lambda: ["billing.read"])
    claims: dict[str, Any] = field(default_factory=dict)


class StubExchange:
    """Обмен со своим токеном на каждого subject (для проверки изоляции)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []

    async def get_service_token(
        self, subject_token: str, audience: str, scopes: Any
    ) -> ServiceToken:
        self.calls.append((subject_token, audience, tuple(scopes)))
        return ServiceToken(
            access_token=f"svc::{subject_token}", expires_at=time.time() + 300
        )


def _billing_policy(**overrides: Any) -> ServicePolicy:
    defaults: dict[str, Any] = {
        "name": "billing",
        "base_url": "http://billing.test",
        