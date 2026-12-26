"""HTTP client for downstream MCP servers with resilience built in.

Reliability model:
  * single shared ``httpx.AsyncClient`` with **hard timeouts**
    (connect: 2s, read/write/pool: 10s by default);
  * **per-server circuit breaker**: after N consecutive failures the server is
    marked OPEN and requests are rejected *before touching the network*;
  * ``tools/call`` gets its own, longer read timeout, and a slow tool opens a
    breaker for that tool only (connect failures and 5xx still count against
    the server);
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
  * requests declare ``Accept: application/json, text/event-stream``; the body
    is read incrementally with a size limit and a total deadline, and an SSE
    call returns as soon as the response with the matching ``id`` arrives;
  * responses are validated as JSON-RPC 2.0 (exactly one of ``result``/``error``,
    matching ``id``); notifications accept ``202``/empty bodies;
  * sessions are never shared between callers. A session id supplied by the
    caller is forwarded as is; otherwise the client may run its own
    ``initialize`` handshake for a stateful server, cached per
    ``(server, principal)``; an anonymous caller's session serves one call.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, cast

import httpx
import structlog
from cachetools import LRUCache

from core.config import MCPServerConfig, Settings
from core.resilience import Bulkhead, CircuitBreaker, CircuitState, RetryPolicy
from core.sse import SSELineSplitter, SSEMessageParser, extract_response_message
from models.jsonrpc import exceeds_depth

logger = structlog.get_logger("mcp_gateway.downstream")

# Statuses worth retrying (transient upstream conditions).
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})

# Streamable HTTP session headers: capture from either name, forward both.
SESSION_HEADER_MCP = "mcp-session-id"
SESSION_HEADER_X = "x-mcp-session-id"
DEFAULT_ACCEPT = "application/json, text/event-stream"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

# 4xx statuses that do say something about upstream health.
BREAKER_FAILURE_4XX = frozenset({408})
# Stateful servers answer these when a session is missing or unknown.
SESSION_STATUS_CODES = frozenset({400, 404})
_MAX_MANAGED_SESSIONS = 10_000
_MAX_TOOL_BREAKERS = 1_000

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

    def __init__(
        self, message: str, *, target_server: str | None, url: str, status_code: int | None = None
    ) -> None:
        super().__init__(message, target_server=target_server, url=url)
        self.status_code = status_code


class SessionExpiredError(UpstreamError):
    """Downstream no longer knows the caller's session (HTTP 404)."""


class CircuitOpenError(UpstreamError):
    """Rejected locally: the server's circuit breaker is OPEN (no network I/O)."""


class BulkheadExhaustedError(UpstreamError):
    """Rejected locally: the server's bulkhead has no free concurrency slot."""


class UserConcurrencyError(BulkheadExhaustedError):
    """Rejected locally: this caller already holds its share of the server's slots."""


def _is_retryable(exc: UpstreamError) -> bool:
    """Timeouts and 502/503/504 are transient; everything else is not retried."""
    return isinstance(exc, UpstreamTimeoutError) or (
        isinstance(exc, UpstreamBadResponseError) and exc.status_code in RETRYABLE_STATUS_CODES
    )


def _is_slow_response(exc: UpstreamTimeoutError) -> bool:
    """The server accepted the request and is still busy (not a connect/pool timeout)."""
    return not isinstance(exc.__cause__, (httpx.ConnectTimeout, httpx.PoolTimeout))


def _tool_key(server_name: str, payload: dict[str, Any]) -> tuple[str, str] | None:
    """Breaker key of a ``tools/call``; ``invoke_operation`` is split by operation."""
    params = payload.get("params")
    if payload.get("method") != "tools/call" or not isinstance(params, dict):
        return None
    name = str(params.get("name"))
    arguments = params.get("arguments")
    if name == "invoke_operation" and isinstance(arguments, dict):
        name = f"{name}:{arguments.get('operation_id')}"
    return server_name, name[:256]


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
            settings.downstream_read_timeout_s,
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
        # in-flight requests per (server, caller); entries vanish at zero
        self._user_inflight: Counter[tuple[str, str]] = Counter()
        self._tool_breakers: LRUCache[tuple[str, str], CircuitBreaker] = LRUCache(
            maxsize=_MAX_TOOL_BREAKERS
        )
        # sessions the gateway opened itself: (server, principal) -> session id
        self._sessions: LRUCache[tuple[str, str], str] = LRUCache(maxsize=_MAX_MANAGED_SESSIONS)

    # ------------------------------------------------------------- accessors --
    @property
    def timeout(self) -> httpx.Timeout:
        return self._client.timeout

    def breaker(self, server_name: str) -> CircuitBreaker:
        """Lazily created per-server circuit breaker (also used by tests/ops)."""
        if server_name not in self._breakers:
            self._breakers[server_name] = self._new_breaker()
        return self._breakers[server_name]

    def _new_breaker(self) -> CircuitBreaker:
        return CircuitBreaker(
            failure_threshold=self._settings.circuit_failure_threshold,
            recovery_timeout_s=self._settings.circuit_recovery_timeout_s,
            time_func=self._time_func,
        )

    def _tool_breaker(self, server_name: str, payload: dict[str, Any]) -> CircuitBreaker | None:
        key = _tool_key(server_name, payload)
        if key is None:
            return None
        breaker: CircuitBreaker | None = self._tool_breakers.get(key)
        if breaker is None:
            breaker = self._tool_breakers[key] = self._new_breaker()
        return breaker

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

    def session_id(self, server_name: str, principal: str) -> str | None:
        """Session the gateway itself opened for this caller (if any)."""
        return self._sessions.get((server_name, principal))

    # ---------------------------------------------------------------- public --
    async def call(
        self,
        server: MCPServerConfig,
        payload: dict[str, Any],
        *,
        allow_retry: bool = False,
        extra_headers: dict[str, str] | None = None,
        session: str | None = None,
        principal: str | None = None,
        caller: str | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """POST a JSON-RPC envelope to the downstream MCP server.

        ``allow_retry=True`` enables retry with exponential backoff + jitter —
        pass it only for idempotent operations (``tools/list``, ``ping``, ...).
        ``extra_headers`` override static/server headers for this call only
        (the exchanged bearer token). ``session`` is the caller's downstream
        session; without it, ``principal`` keys a gateway-managed one.
        ``caller`` identifies the authenticated user (not the session) for the
        per-user concurrency limit; None leaves the call unlimited.
        ``on_session`` receives a session id issued by this response. A payload
        without ``id`` is a notification and yields ``{}``. Raises typed
        :class:`UpstreamError` subclasses on failure.
        """
        with self._user_slot(server, caller):
            return await self._call_with_session(
                server, payload, allow_retry, extra_headers, session, principal, on_session
            )

    @contextmanager
    def _user_slot(self, server: MCPServerConfig, caller: str | None) -> Iterator[None]:
        limit = self._settings.downstream_max_concurrency_per_user
        if caller is None or limit == 0:
            yield
            return
        key = (server.name, caller)
        if self._user_inflight[key] >= limit:
            raise UserConcurrencyError(
                "Too many concurrent requests to this MCP server, retry later",
                target_server=server.name,
                url=str(server.url),
            )
        self._user_inflight[key] += 1
        try:
            yield
        finally:
            self._user_inflight[key] -= 1
            if not self._user_inflight[key]:
                del self._user_inflight[key]

    async def _call_with_session(
        self,
        server: MCPServerConfig,
        payload: dict[str, Any],
        allow_retry: bool,
        extra_headers: dict[str, str] | None,
        session: str | None,
        principal: str | None,
        on_session: Callable[[str], None] | None,
    ) -> dict[str, Any]:
        url = str(server.url)
        budget = self._settings.downstream_total_timeout_s
        if payload.get("method") == "tools/call":
            budget = max(
                budget,
                self._settings.downstream_tool_timeout_s
                + self._settings.downstream_connect_timeout_s,
            )
        deadline = asyncio.get_running_loop().time() + budget
        # the gateway runs the handshake itself when the caller brought no session;
        # it is cached only for an identifiable caller, never shared by anonymous ones
        managed = session is None and payload.get("method") != "initialize"
        key = (server.name, principal) if principal is not None else None
        active = self._sessions.get(key) if managed and key else session
        try:
            return await self._call_guarded(
                server, payload, allow_retry, extra_headers, active, on_session, deadline
            )
        except UpstreamBadResponseError as exc:
            if exc.status_code not in SESSION_STATUS_CODES:
                raise
            if session is not None and exc.status_code == 404:
                raise SessionExpiredError(
                    "Upstream MCP session expired", target_server=server.name, url=url
                ) from exc
            if not managed:
                raise
            if key:
                self._sessions.pop(key, None)
            opened = await self._open_session(server, extra_headers, deadline)
            if opened is None:
                raise
            if key:
                self._sessions[key] = opened
            return await self._call_guarded(
                server, payload, allow_retry, extra_headers, opened, on_session, deadline
            )

    async def probe(
        self, server: MCPServerConfig, extra_headers: dict[str, str] | None = None
    ) -> bool:
        """Reachability check for /readyz; bypasses the user-traffic breaker and bulkhead."""
        payload = {"jsonrpc": "2.0", "id": "readyz", "method": "tools/list"}
        try:
            async with asyncio.timeout(self._settings.downstream_read_timeout_s):
                await self._post(server, payload, extra_headers, None, None)
        except UpstreamBadResponseError as exc:
            return exc.status_code in SESSION_STATUS_CODES  # alive, wants a session
        except (UpstreamError, TimeoutError):
            return False
        return True

    # ------------------------------------------------------------- internals --
    async def _open_session(
        self,
        server: MCPServerConfig,
        extra_headers: dict[str, str] | None,
        deadline: float,
    ) -> str | None:
        """``initialize`` + ``notifications/initialized``; None if the server issues no session."""
        issued: list[str] = []
        initialize = {
            "jsonrpc": "2.0",
            "id": "gw-init",
            "method": "initialize",
            "params": {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[-1],
                "capabilities": {},
                "clientInfo": {"name": "mcp-gateway", "version": "0.10.0"},
            },
        }
        try:
            await self._call_guarded(
                server, initialize, False, extra_headers, None, issued.append, deadline
            )
            if not issued:
                return None
            await self._call_guarded(
                server,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                False,
                extra_headers,
                issued[0],
                None,
                deadline,
            )
        except UpstreamError as exc:
            logger.warning(
                "client.session_handshake_failed", target_server=server.name, reason=exc.message
            )
            return None
        return issued[0]

    async def _call_guarded(
        self,
        server: MCPServerConfig,
        payload: dict[str, Any],
        allow_retry: bool,
        extra_headers: dict[str, str] | None,
        session: str | None,
        on_session: Callable[[str], None] | None,
        deadline: float,
    ) -> dict[str, Any]:
        """Breaker + bulkhead + retry around :meth:`_post`."""
        log = logger.bind(target_server=server.name)
        url = str(server.url)
        breaker = self.breaker(server.name)
        bulkhead = self.bulkhead(server.name)
        attempts = self._retry_policy.max_attempts if allow_retry else 1
        loop = asyncio.get_running_loop()

        tool = self._tool_breaker(server.name, payload)

        for attempt in range(1, attempts + 1):
            # --- local rejections: no network I/O ------------------------------
            if not breaker.allow_request():
                log.warning("client.circuit_open", state=breaker.state.value)
                raise CircuitOpenError(
                    "Upstream MCP server temporarily unavailable",
                    target_server=server.name,
                    url=url,
                )
            probing = breaker.state is CircuitState.HALF_OPEN
            if tool is not None and not tool.allow_request():
                if probing:
                    breaker.release_probe()
                log.warning("client.tool_circuit_open", state=tool.state.value)
                raise CircuitOpenError(
                    "Upstream MCP tool temporarily unavailable",
                    target_server=server.name,
                    url=url,
                )
            tool_probing = tool is not None and tool.state is CircuitState.HALF_OPEN
            judged = tool_judged = False
            retry_error: UpstreamError
            try:
                if bulkhead.is_full():
                    log.debug("client.bulkhead_exhausted")
                    raise BulkheadExhaustedError(
                        "Upstream MCP server at capacity",
                        target_server=server.name,
                        url=url,
                    )
                async with bulkhead:
                    try:
                        async with asyncio.timeout_at(deadline):
                            data = await self._post(
                                server, payload, extra_headers, session, on_session
                            )
                    except TimeoutError as exc:
                        if tool is None:
                            breaker.record_failure()
                            judged = True
                        else:
                            tool.record_failure()
                            tool_judged = True
                        raise UpstreamTimeoutError(
                            "Upstream MCP server timed out", target_server=server.name, url=url
                        ) from exc
                    except UpstreamNetworkError:
                        breaker.record_failure()
                        judged = True
                        log.error("upstream.network_error", url=url)
                        raise
                    except (UpstreamTimeoutError, UpstreamBadResponseError) as exc:
                        if (
                            tool is not None
                            and isinstance(exc, UpstreamTimeoutError)
                            and _is_slow_response(exc)
                        ):
                            tool.record_failure()
                            tool_judged = True
                        else:
                            judged = self._judge(breaker, exc)
                        if not (allow_retry and attempt < attempts and _is_retryable(exc)):
                            raise
                        retry_error = exc
                    else:
                        breaker.record_success()
                        judged = True
                        if tool is not None:
                            tool.record_success()
                            tool_judged = True
                        return data
            finally:
                if probing and not judged:
                    breaker.release_probe()
                if tool is not None and tool_probing and not tool_judged:
                    tool.release_probe()

            # backoff happens outside the bulkhead: a sleeping retry holds no slot
            delay = self._retry_policy.delay_for(attempt)
            if loop.time() + delay >= deadline:
                raise retry_error
            log.warning(
                "client.retry_scheduled",
                attempt=attempt,
                delay_s=round(delay, 4),
                error_type=type(retry_error).__name__,
            )
            await self._sleep(delay)

        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _judge(breaker: CircuitBreaker, exc: UpstreamError) -> bool:
        """Feed the breaker; returns False when the outcome says nothing about health."""
        status = exc.status_code if isinstance(exc, UpstreamBadResponseError) else None
        if status is not None and 400 <= status < 500 and status not in BREAKER_FAILURE_4XX:
            if status == 429:
                return False
            breaker.record_success()  # the server is alive; the request was wrong
            return True
        breaker.record_failure()
        return True

    def _outbound_headers(
        self,
        server: MCPServerConfig,
        extra_headers: dict[str, str] | None = None,
        session: str | None = None,
    ) -> httpx.Headers:
        """Static headers + traceparent + session id + Accept; overrides last.

        ``httpx.Headers`` merges case-insensitively, so an override never ends
        up duplicated next to a differently-cased static header.
        """
        headers = httpx.Headers(server.headers)
        for name in (SESSION_HEADER_MCP, SESSION_HEADER_X):
            headers.pop(name, None)
        if self._header_provider is not None:
            headers.update(self._header_provider())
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
        extra_headers: dict[str, str] | None,
        session: str | None,
        on_session: Callable[[str], None] | None,
    ) -> dict[str, Any]:
        """Single transport attempt; raises typed errors (raw, pre-retry)."""
        url = str(server.url)
        request = self._client.build_request(
            "POST",
            url,
            json=payload,
            headers=self._outbound_headers(server, extra_headers, session),
            timeout=self._request_timeout(payload),
        )
        try:
            response = await self._client.send(request, stream=True)
            try:
                issued = response.headers.get(SESSION_HEADER_MCP) or response.headers.get(
                    SESSION_HEADER_X
                )
                if issued and on_session is not None:
                    on_session(issued)
                return await self._read_response(response, server, payload)
            finally:
                await response.aclose()
        # week 7 (chaos-lite): the connection may die at any stage, including
        # mid-body — every transport failure becomes a typed gateway error.
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(
                "Upstream MCP server timed out", target_server=server.name, url=url
            ) from exc
        except httpx.TransportError as exc:
            raise UpstreamNetworkError(
                "Upstream MCP server unreachable", target_server=server.name, url=url
            ) from exc
        except httpx.DecodingError as exc:
            raise UpstreamBadResponseError(
                "Upstream MCP server returned an undecodable body",
                target_server=server.name,
                url=url,
            ) from exc

    def _request_timeout(self, payload: dict[str, Any]) -> httpx.Timeout:
        if payload.get("method") != "tools/call":
            return self._client.timeout
        return httpx.Timeout(
            self._settings.downstream_tool_timeout_s,
            connect=self._settings.downstream_connect_timeout_s,
        )

    def _bad_response(
        self, message: str, server: MCPServerConfig, response: httpx.Response
    ) -> UpstreamBadResponseError:
        return UpstreamBadResponseError(
            message,
            target_server=server.name,
            url=str(server.url),
            status_code=response.status_code,
        )

    async def _read_response(
        self, response: httpx.Response, server: MCPServerConfig, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if response.status_code >= 300:
            raise self._bad_response("Upstream MCP server returned an error", server, response)
        if "id" not in payload:
            return {}  # notification: 202 / empty body is the expected answer

        if "text/event-stream" in response.headers.get("content-type", ""):
            data: Any = await self._read_sse(response, server, payload)
        else:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                self._check_size(len(body), server, response)
            try:
                data = json.loads(bytes(body))
            except (ValueError, RecursionError) as exc:
                raise self._bad_response(
                    "Upstream MCP server returned a non-JSON body", server, response
                ) from exc

        if not self._is_valid_response(data, payload["id"]):
            raise self._bad_response(
                "Upstream MCP server returned an invalid JSON-RPC response", server, response
            )
        return cast("dict[str, Any]", data)

    @staticmethod
    def _is_valid_response(data: Any, request_id: Any) -> bool:
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
            return False
        if ("result" in data) == ("error" in data) or exceeds_depth(data):
            return False
        if "error" in data:
            error = data["error"]
            if not isinstance(error, dict) or not isinstance(error.get("code"), int):
                return False
            if data.get("id") is None:
                return True  # the server could not read our id
        return type(data.get("id")) is type(request_id) and data.get("id") == request_id

    def _check_size(self, size: int, server: MCPServerConfig, response: httpx.Response) -> None:
        if size > self._settings.downstream_max_response_bytes:
            raise self._bad_response("Upstream MCP server response is too large", server, response)

    async def _read_sse(
        self, response: httpx.Response, server: MCPServerConfig, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Consume an SSE body and return as soon as our response shows up.

        An interrupted stream (SSE disconnect) is only fatal when the response
        had not arrived yet.
        """
        log = logger.bind(target_server=server.name)
        splitter = SSELineSplitter()
        parser = SSEMessageParser()
        size = 0
        try:
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                self._check_size(size, server, response)
                for line in splitter.feed(chunk):
                    message = extract_response_message(parser.feed(line), payload.get("id"))
                    if message is not None:
                        return message
        except httpx.TimeoutException:
            raise
        except httpx.TransportError as exc:
            log.warning("sse.stream_interrupted", error_type=type(exc).__name__)

        raise self._bad_response(
            "Upstream MCP server returned an incomplete SSE response", server, response
        )

    async def aclose(self) -> None:
        await self._client.aclose()
