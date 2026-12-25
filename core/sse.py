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

import codecs
import json
import re
from typing import Any

# SSE allows exactly CR, LF and CRLF as line ends (not U+2028/U+2029/U+0085).
_LINE_END = re.compile(r"\r\n|\r|\n")


class SSELineSplitter:
    """Turn raw body chunks into SSE lines, tolerant to splits inside CRLF or UTF-8."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
        self._buffer = ""
        self._skip_lf = False

    def feed(self, chunk: bytes) -> list[str]:
        text = self._decoder.decode(chunk)
        if not text:
            return []
        if self._skip_lf and text.startswith("\n"):
            text = text[1:]
        # a trailing CR ends the line now; a following LF belongs to the same CRLF
        self._skip_lf = text.endswith("\r")
        parts = _LINE_END.split(self._buffer + text)
        self._buffer = parts.pop()
        return parts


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
        except (ValueError, RecursionError):
            return []  # non-JSON payload (heartbeat text, etc.) — skip
        return [message] if isinstance(message, dict) else []


def is_response(message: dict[str, Any]) -> bool:
    """True for a JSON-RPC response (not a notification or server request)."""
    return "result" in message or "error" in message


def extract_response_message(
    messages: list[dict[str, Any]],
    request_id: Any = None,
) -> dict[str, Any] | None:
    """Pick the JSON-RPC response from collected SSE messages.

    With a ``request_id`` only the exact match counts: a response addressed to
    another request is never substituted.
    """
    for message in messages:
        if is_response(message) and (request_id is None or message.get("id") == request_id):
            return message
    return None
