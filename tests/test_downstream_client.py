"""Unit tests: hard timeouts and network-failure translation in DownstreamClient."""

from __future__ import annotations

import httpx
import pytest

from services.downstream_client import (
    DownstreamClient,
    UpstreamBadResponseError,
    UpstreamNetworkError,
    UpstreamTimeoutError,
)
from tests.conftest import FS_SERVER, make_client, make_settings

PAYLOAD = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


class TestTimeouts:
    async def test_connect_timeout_is_two_seconds(self):
        client = DownstreamClient(make_settings())
        assert client.timeout.connect == pytest.approx(2.0)
        await client.aclose()

    async def test_read_timeout_is_ten_seconds(self):
        client = DownstreamClient(make_settings())
        assert client.timeout.read == pytest.approx(10.0)
        await client.aclose()

    async def test_connect_timeout_raises_upstream_timeout_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("connect timed out", request=request)

        client = make_client(handler)
        with pytest.raises(UpstreamTimeoutError) as exc_info:
            await client.call(FS_SERVER, PAYLOAD)
        assert exc_info.value.target_server == "fs"
        assert exc_info.value.message  # sanitized message present
        await client.aclose()

    async def test_read_timeout_raises_upstream_timeout_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        client = make_client(handler)
        with pytest.raises(UpstreamTimeoutError):
            await client.call(FS_SERVER, PAYLOAD)
        await client.aclose()


class TestNetworkErrors:
    async def test_connect_error_raises_upstream_network_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        client = make_client(handler)
        with pytest.raises(UpstreamNetworkError) as exc_info:
            await client.call(FS_SERVER, PAYLOAD)
        assert exc_info.value.target_server == "fs"
        await client.aclose()

    async def test_read_error_raises_upstream_network_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("connection reset", request=request)

        client = make_client(handler)
        with pytest.raises(UpstreamNetworkError):
            await client.call(FS_SERVER, PAYLOAD)
        await client.aclose()


class TestResponses:
    async def test_success_returns_decoded_json(self):
        expected = {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=expected)

        client = make_client(handler)
        data = await client.call(FS_SERVER, PAYLOAD)
        assert data == expected
        await client.aclose()

    async def test_http_error_status_raises_bad_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        client = make_client(handler)
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, PAYLOAD)
        await client.aclose()

    async def test_non_json_body_raises_bad_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>not json</html>")

        client = make_client(handler)
        with pytest.raises(UpstreamBadResponseError):
            await client.call(FS_SERVER, PAYLOAD)
        await client.aclose()
