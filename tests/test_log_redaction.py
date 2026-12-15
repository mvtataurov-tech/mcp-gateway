"""Гигиена логов (шаг 8, п.11): ни Authorization-заголовка, ни access token'ов,
ни client secret не попадают в лог на полном пути exchange → downstream."""

import logging

import httpx
import pytest

from mcp_gateway import executor as executor_module
from mcp_gateway.executor import DownstreamExecutor, ExecutorContext
from mcp_gateway.service_policy import ServicePolicy
from mcp_gateway.token_exchange import TokenExchangeClient

# Маркеры «секретов»: если хоть один просочится в caplog — тест падает.
SUBJECT_TOKEN = "subject-token-SECRETVALUE"
CLIENT_SECRET = "client-secret-SECRETVALUE"
SERVICE_TOKEN = "svc-token-SECRETVALUE"


def _policy() -> ServicePolicy:
    return ServicePolicy(
        name="billing",
        base_url="http://billing.test",
        audience="api://billing",
        scopes_read=("billing.read",),
    )


async def test_no_secrets_in_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    captured: list[httpx.Request] = []

    def idp_handler(request: httpx.Request) -> httpx.Response:
        # Sanity: секрет реально ушёл в форму обмена к IdP.
        form = request.content.decode()
        assert SUBJECT_TOKEN in form
        return httpx.Response(200, json={"access_token": SERVICE_TOKEN, "expires_in": 300})

    def downstream_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    exchange = TokenExchangeClient(
        token_url="https://idp.test/token",
        client_id="gw-client",
        client_secret=CLIENT_SECRET,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(idp_handler)),
    )
    downstream_client = httpx.AsyncClient(
        transport=httpx.MockTransport(downstream_handler), base_url="http://billing.test"
    )
    monkeypatch.setattr(
        executor_module,
        "current_executor_context",
        lambda: ExecutorContext(token=SUBJECT_TOKEN, client_id="agent-1", scopes=("billing.read",)),
    )

    executor = DownstreamExecutor(_policy(), exchange, metrics=None, client=downstream_client)
    with caplog.at_level(logging.DEBUG):
        response = await executor.call("GET", "/customers")

    # Sanity: поток отработал — вниз ушёл обменный токен.
    assert response.status_code == 200
    assert captured[0].headers["Authorization"] == f"Bearer {SERVICE_TOKEN}"

    logs = caplog.text
    for secret in (SUBJECT_TOKEN, CLIENT_SECRET, SERVICE_TOKEN):
        assert secret not in logs, "секрет просочился в лог"
    # И заголовок/значение Bearer тоже.
    assert "Bearer" not in logs
    assert "authorization" not in logs.lower()
