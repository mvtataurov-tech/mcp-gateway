"""Unit tests: incremental SSE frame parser and response-message extraction."""

from __future__ import annotations

from core.sse import SSEMessageParser, extract_response_message


class TestSSEMessageParser:
    def test_single_frame_dispatched_on_blank_line(self):
        parser = SSEMessageParser()
        assert parser.feed("event: message") == []
        assert parser.feed('data: {"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}') == []

        messages = parser.feed("")
        assert len(messages) == 1
        assert messages[0]["result"] == {"ok": True}

    def test_multiline_data_joined_with_newline(self):
        parser = SSEMessageParser()
        parser.feed("data: {")
        parser.feed('data:   "a": 1}')
        assert parser.feed("") == [{"a": 1}]

    def test_comment_keepalive_ignored(self):
        parser = SSEMessageParser()
        assert parser.feed(": keep-alive") == []
        parser.feed('data: {"jsonrpc": "2.0", "id": 1, "result": {}}')
        assert parser.feed("") == [{"jsonrpc": "2.0", "id": 1, "result": {}}]

    def test_event_id_retry_fields_ignored(self):
        parser = SSEMessageParser()
        parser.feed("event: message")
        parser.feed("id: 42")
        parser.feed("retry: 3000")
        parser.feed('data: {"jsonrpc": "2.0", "method": "notifications/progress"}')
        assert parser.feed("") == [{"jsonrpc": "2.0", "method": "notifications/progress"}]

    def test_non_json_data_skipped(self):
        parser = SSEMessageParser()
        parser.feed("data: hello heartbeat")
        assert parser.feed("") == []

    def test_blank_line_without_data_emits_nothing(self):
        parser = SSEMessageParser()
        assert parser.feed("") == []

    def test_non_dict_json_payload_skipped(self):
        parser = SSEMessageParser()
        parser.feed("data: [1, 2, 3]")
        assert parser.feed("") == []

    def test_incomplete_trailing_frame_yields_nothing(self):
        """SSE disconnect: a frame without its blank-line terminator is dropped."""
        parser = SSEMessageParser()
        parser.feed('data: {"jsonrpc": "2.0", "id": 1')
        # stream ends here — no feed("") ever happens
        assert parser._data_lines == [
            '{"jsonrpc": "2.0", "id": 1'
        ]  # noqa: SLF001 — white-box check


class TestExtractResponseMessage:
    def test_matches_request_id(self):
        messages = [
            {"jsonrpc": "2.0", "method": "notifications/message"},
            {"jsonrpc": "2.0", "id": 7, "result": {}},
        ]
        assert extract_response_message(messages, request_id=7) == messages[1]

    def test_never_substitutes_a_foreign_id(self):
        messages = [{"jsonrpc": "2.0", "id": "other", "result": {}}]
        assert extract_response_message(messages, request_id=1) is None

    def test_notifications_ignored(self):
        messages = [{"jsonrpc": "2.0", "method": "notifications/progress"}]
        assert extract_response_message(messages, request_id=1) is None

    def test_empty_messages(self):
        assert extract_response_message([], request_id=1) is None
