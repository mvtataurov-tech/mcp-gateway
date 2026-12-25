"""Helpers for tests that drive the whole gateway with a fake downstream."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
from fastapi.testclient import TestClient

from main import create_app
from services.aggregator import ToolsAggregator
from services.downstream_client import DownstreamClient
from tests.conftest import make_settings

Handler = Callable[[httpx.Request], httpx.Response]


def rpc(method: str, params: Any = None, request_id: Any = 1) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


def reply(request: httpx.Request, result: Any, **headers: str) -> httpx.Response:
    request_id = json.loads(request.content)["id"]
    return httpx.Response(
        200, headers=headers, json={"jsonrpc": "2.0", "id": request_id, "result": result}
    )


def tools_reply(request: httpx.Request, *names: str) -> httpx.Response:
    return reply(request, {"tools": [{"name": name} for name in names]})


class Gateway:
    """The app with its lifespan running; downstream calls go to ``handler``."""

    def __init__(self, handler: Handler, app_kwargs: dict[str, Any] | None = None, **settings: Any):
        self.settings = make_settings(**settings)
        self.app = create_app(self.settings, **(app_kwargs or {}))
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.downstream = DownstreamClient(
            self.settings, transport=httpx.MockTransport(handler), sleep=self._no_sleep
        )
        self.app.state.downstream_client = self.downstream
        self.app.state.aggregator = ToolsAggregator(
            self.app.state.registry,
            self.downstream,
            token_service=self.app.state.token_exchange,
            namespace=self.settings.tool_namespace,
        )

    @staticmethod
    async def _no_sleep(delay: float) -> None:
        return None

    def post(self, body: Any, **headers: str):
        return self.client.post(
            "/mcp", json=body, headers={k.replace("_", "-"): v for k, v in headers.items()}
        )

    def close(self) -> None:
        self.client.__exit__(None, None, None)
