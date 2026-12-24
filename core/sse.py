"""Incremental SSE frame parser for Streamable HTTP MCP responses.

The target mcp-server (FastMCP streamable-http) may answer ``POST /mcp`` with
either ``application/json`` or ``text/event-stream``. Frames look like::

    event: message
    data: {"jsonrpc": "2.0", "id": 1, "result": {...}}
    <blank line>

The parser is intentionally minimal — JSON-RPC only needs the ``data``
payloads:
  * comments / keep-alives (lines starting with ``:``) are ignored;
  * ``event``, ``id`` and ``retry`` fields are tracked-but-irrelevant;
  * multi-line ``data`` is joined with ``\n`` before parsing;
  * a frame is dispatched on the blank line;
  * an incomplete trailing frame (SSE disconnect) yields nothing — the caller
    decides whether the messages collected so far suffice.
"""

from __future__ import annotations

import json
from typing import Any


class SSEMessageParser:
    """Feed lines incrementally; completed frames yield JSON-RPC message dicts."""

    def __init__(self) -> None:
        self._data_lines: list[str] = []

    def feed(self, line: str) -> list[dict[str, Any]]:
        """Consume one SSE line; returns messages dispatched by this line."""
        if not line:
            return self._flush()
        if line.startswith(":"):
            return []  # comment / keep-alive
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data_lines.append(value)
        return []  # event/id/retry fields carry no JSON-RPC payload

    def _flush(self) -> list[dict[str, Any]]:
        if not self._data_lines:
            return []
        data = "\n".join(self._data_lines)
        self._data_lines.clear()
        try:
            message = json.loads(data)
        except ValueError:
            return []  # non-JSON payload (heartbeat text, etc.) — skip
        return [message] if isinstance(message, dict) else []


def extract_response_message(
    messages: list[dict[str, Any]],
    request_id: Any = None,
) -> dict[str, Any] | None:
    """Pick the JSON-RPC response from collected SSE messages.

    Preference order: exact ``id`` match → first message carrying
    ``result``/``error`` (notifications without either are skipped).
    """
    fallback: dict[str, Any] | None = None
    for message in messages:
        if "result" not in message and "error" not in message:
            continue  # notification / server-initiated message
        if request_id is not None and message.get("id") == request_id:
            return message
        if fallback is None:
            fallback = message
    return fallback
