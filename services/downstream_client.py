"""HTTP client for downstream MCP servers with resilience built in.

Reliability model:
  * single shared ``httpx.AsyncClient`` with **hard timeouts**
    (connect: 2s, read/write/pool: 10s by default);
  * **per-server circuit breaker**: after N consecutive failures the server is
    marked OPEN and requests are rejected *before touching the network*;
  * **per-server bulkhead**: bounded concurrency per MCP server so a storm
    against one slow server cannot exhaust shared pool resources;
  * **retry with exponential backoff + full jitter**, opt-in via
    ``allow_retry=True`` (idempotent methods only — ``tools/call`` stays
    single-shot to avoid duplicated side effects);
  * every transport failure is translated into a typed gateway error whose
    ``message`` is sanitized for clients while ``url``/``target_server`` go
    to logs only — including **mid-body disconnects** (week 7): a reset or
    timeout while buffering an already-committed JSON response is translated
    in ``_post`` instead of escaping as a raw HTTP 500;
  * optional ``header_provider`` injects per-request headers (W3C traceparent)
    into every downstream call;
  * week 6: optional per-call ``extra_headers`` override static/server headers
    last — the token-exchange flow uses this to inject the exchanged bearer
    token without mutating shared server config.

Streamable HTTP contract (mcp-server compatibility, week 5):
  * requests declare ``Accept: application/json, text/event-stream`` and the
    response body is **streamed**; ``text/event-stream`` responses are parsed
    frame-by-frame by :mod:`core.sse` — an SSE disconnect mid-body keeps the
    messages collected so far instead of crashing;
  * session ids issued by downstream servers (``Mcp-Session-Id`` or
    ``X-MCP-Session-Id`` response headers) are captured per server and echoed
    back on subsequent requests under **both** header names.
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable

import httpx
import structlog

from core.config import MCPServerConfig, Settings
from core.resilience import Bulkhead, CircuitBreaker, RetryPolicy
from core.sse import SSEMessageParser, extract_response_message

logger = structlog.get_logger("mcp_gateway.downstream")

# Statuses worth retrying (transient upstream conditions).
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})

# Streamable HTTP session headers: capture from either name, forward both.
SESSION_HEADER_MCP = "mcp-session-id"
SESSION_HEADER_X = "x-mcp-session-id"
DEFAULT_ACCEPT = "application/json, text/event-stream"

HeaderProvider = Callable[[], dict[str, str]]


# --------------------------------------------------------------------------- #
# Typed gateway errors
# --------------------------------------------------------------------------- #
class UpstreamError(Exception):
    """Base class for downstream failures.

    ``message`` is safe to expose to clients (sanitized);
    ``url`` / ``target_server`` are for logs and observability only.
    """

    def __init__(self, message: str, *, target_server: str | None, url: str) -> None:
        super().__init__(message)
        self.message = message
        self.target_server = target_server
        self.url = url


class UpstreamTimeoutError(UpstreamError):
    """Downstream connect/read timeout."""


class UpstreamNetworkError(UpstreamError):
    """DNS / TCP / TLS level failure (connection refused, reset, ...)."""


class UpstreamBadResponseError(UpstreamError):
    """Downstream answered with an error status or a non-JSON body."""

    def __init__(self, message: str, *, target_server: str | None, url: str, status_code: int | None = None) -> None:
        super().__init__(message, target_server=target_server, url=url)
        self.status_code = status_code


class CircuitOpenError(UpstreamError):
    """Rejected locally: the server's circuit breaker is OPEN (no network I/O)."""


class BulkheadExhaustedError(UpstreamError):
    """Rejected locally: the server's bulkhead has no free concurrency slot."""


def _is_retryable(exc: UpstreamError) -> bool:
    """Timeouts and 502/503/504 are transient; everything else is not retried."""
    if isinstance(exc, UpstreamTimeoutError):
        return True
    if isinstance(exc, UpstreamBadResponseError):
        return exc.status_code in RETRYABLE_STATUS_CODES
    return False


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class DownstreamClient:
    """Failure-tolerant wrapper over ``httpx.AsyncClient`` with CB/retry/bulkhead."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        time_func: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[float, float], float] = random.uniform,
        header_provider: HeaderProvider | None = None,
    ) -> None:
        timeout = httpx.Timeout(
            read=settings.downstream_read_timeout_s,
            connect=settings.downstream_connect_timeout_s,
        )
        limits = httpx.Limits(
            max_connections=settings.downstream_pool_max_connections,
            max_keepalive_connections=settings.downstream_pool_max_keepalive,
        )
        self._client = httpx.AsyncClient(
            timeout=timeout,
            limits=limits,
            follow_redirects=False,
            transport=transport,  # injectable for tests (MockTransport / ASGITransport)
        )
        self._settings = settings
        self._time_func = time_func
        self._sleep = sleep
        self._header_provider = header_provider
        self._retry_policy = RetryPolicy(
            max_attempts=settings.retry_max_attempts,
            base_delay_s=settings.retry_base_delay_s,
            max_delay_s=settings.retry_max_delay_s,
            rng=rng,
        )
        self._breakers: dict[str, CircuitBreaker] = {}
        self._bulkheads: dict[str, Bulkhead] = {}
        self._sessions: dict[str, str] = {}  # server name -> session id

    # ------------------------------------------------------------- accessors --
    @property
    def timeout(self) -> httpx.Timeout:
        return self._client.timeout

    def breaker(self, server_name: str) -> CircuitBreaker:
        """Lazily created per-server circuit breaker (also used by tests/ops)."""
        if server_name not in self._breakers:
            self._breakers[server_name] = CircuitBreaker(
                failure_threshold=self._settings.circuit_failure_threshold,
                recovery_timeout_s=self._settings.circuit_recovery_timeout_s,
                time_func=self._time_func,
            )
        return self._breakers[server_name]

    def bulkhead(self, server_name: str) -> Bulkhead:
        """Lazily created per-server bulkhead (bounded concurrency)."""
        if server_name not in self._bulkheads:
            self._bulkheads[server_name] = Bulkhead(
                max_concurrency=self._settings.downstream_max_concurrency_per_server
            )
        return self._bulkheads[server_name]

    def breaker_states(self) -> dict[str, str]:
        """``server -> state`` snapshot for the Prometheus CB gauge."""
        return {name: cb.state.value for name, cb in self._breakers.items()}

    def session_id(self, server_name: str) -> str | None:
        """Session id captured from the last response of this server (if any)."""
        return self._sessions.get(server_name)

    # ---------------------------------------------------------------- public --
    async def call(
        self,
        server: MCPServerConfig,
        payload: dict[str, Any],
        *,
        allow_retry: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST a JSON-RPC envelope to the downstream MCP server.

        ``allow_retry=True`` enables retry with exponential backoff + jitter —
        pass it only for idempotent operations (``tools/list``, ``ping\\", ...).
        ``extra_headers`` override static/server headers for this call only
        (week 6: the exchanged bearer token). Raises typed :class:`UpstreamError`
        subclasses on failure.
        """
        log = logger.bind(target_server=server.name)
        url = str(server.url)
        breaker = self.breaker(server.name)
        bulkhead = self.bulkhead(server.name)
        attempts = self._retry_policy.max_attempts if allow_retry else 1

        for attempt in range(1, attempts + 1):
            # --- local rejections: no network I/O ------------------------------
            if not breaker.allow_request():
                log.warning("client.circuit_open", state=breaker.state.value)
                raise CircuitOpenError(
                    "Upstream MCP server temporarily unavailable",
                    target_server=server.name,
                    url=url,
                )
            if bulkhead.is_full():
                log.warning("client.bulkhead_exhausted")
                raise BulkheadExhaustedError(
                    "Upstream MCP server at capacity",
                    target_server=server.name,
                    url=url,
                )

            async with bulkhead:
                try:
                    data = await self._post(server, payload, extra_headers)
                except UpstreamNetworkError as exc:
                    breaker.record_failure()
                    log.error("upstream.network_error", url=url, error_type=type(exc).__name__)
                    raise UpstreamNetworkError(
                        "Upstream MCP server unreachable",
                        target_server=server.name,
                        url=url,
                    ) from exc
                except (UpstreamTimeoutError, UpstreamBadResponseError) as exc:
                    breaker.record_failure()
                    if not (allow_retry and attempt < attempts and _is_retryable(exc)):
                        raise
                    delay = self._retry_policy.delay_for(attempt)
                    log.warning(
                        "client.retry_scheduled",
                        attempt=attempt,
                        delay_s=round(delay, 4),
                        error_type=type(exc).__name__,
                    )
                    await self._sleep(delay)
                    continue
                else:
                    breaker.record_success()
                    return data

        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------- internals --
    def _outbound_headers(
        self,
        server: MCPServerConfig,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Static headers + traceparent + session id + Accept; overrides last."""
        headers = dict(server.headers)
        if self._header_provider is not None:
            headers.update(self._header_provider())
        session = self._sessions.get(server.name)
        if session:
            # forward under both names: Mcp-Session-Id (MCP spec) and
            # X-MCP-Session-Id (gateway/proxy convention).
            headers[SESSION_HEADER_MCP] = session
            headers[SESSION_HEADER_X] = session
        headers.setdefault("accept", DEFAULT_ACCEPT)
        if extra_headers:
            # per-request overrides win — e.g. the exchanged bearer token (week 6)
            headers.update(extra_headers)
        return headers

    async def _post(
        self,
        server: MCPServerConfig,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Single transport attempt; raises typed errors (raw, pre-retry)."""
        url = str(server.url)
        request = self._client.build_request(
            "POST", url, json=payload, headers=self._outbound_headers(server, extra_headers)
        )
        try:
            response = await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(
                "Upstream MCP server timed out",
                target_server=server.name,
                url=url,
            ) from exc
        except httpx.NetworkError as exc:
            raise UpstreamNetworkError(
                "Upstream MCP server unreachable",
                target_server=server.name,
                url=url,
            ) from exc

        try:
            session_id = response.headers.get(SESSION_HEADER_MCP) or response.headers.get(SESSION_HEADER_X)
            if session_id:
                self._sessions[server.name] = session_id

            content_type = response.headers.get("content-type", "")
            if "text/event-stream" in content_type:
                return await self._read_sse(response, server, payload)

            if response.status_code >= 400:
                raise UpstreamBadResponseError(
                    "Upstream MCP server returned an error",
                    target_server=server.name,
                    url=url,
                    status_code=response.status_code,
                )

            # week 7 (chaos-lite): the connection may die *while buffering* an
            # already-committed JSON body — translate before it escapes as a 500.
            try:
                await response.aread()
            except httpx.TimeoutException as exc:
                raise UpstreamTimeoutError(
                    "Upstream MCP server timed out",
                    target_server=server.name,
                    url=url,
                ) from exc
            except httpx.ReadError as exc:
                raise UpstreamNetworkError(
                    "Upstream MCP server unreachable",
                    target_server=server.name,
                    url=url,
                ) from exc

            try:
                return response.json()
            except ValueError as exc:
                raise UpstreamBadResponseError(
                    "Upstream MCP server returned a non-JSON body",
                    target_server=server.name,
                    url=url,
                ) from exc
        finally:
            await response.aclose()

    async def _read_sse(self, response: httpx.Response, server: MCPServerConfig, payload: dict[str, Any]) -> dict[str, Any]:
        """Consume an SSE body frame-by-frame and extract the JSON-RPC response.

        An interrupted stream (SSE disconnect) is not fatal: whatever complete
        frames arrived before the break are used; only a stream that never
        delivered a response message fails with :class:`UpstreamBadResponseError`.
        """
        log = logger.bind(target_server=server.name)
        parser = SSEMessageParser()
        messages: list[dict[str, Any]] = []
        try:
            async for line in response.aiter_lines():
                messages.extend(parser.feed(line))
        except httpx.ReadError as exc:
            log.warning("sse.stream_interrupted", error_type=type(exc).__name__, collected=len(messages))
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(
                "Upstream MCP server timed out",
                target_server=server.name,
                url=str(server.url),
            ) from exc

        message = extract_response_message(messages, payload.get("id"))
        if message is None:
            raise UpstreamBadResponseError(
                "Upstream MCP server returned an incomplete SSE response",
                target_server=server.name,
                url=str(server.url),
                status_code=response.status_code,
            )
        return message

    async def aclose(self) -> None:
        await self._client.aclose()
