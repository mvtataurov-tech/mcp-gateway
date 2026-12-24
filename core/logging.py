"""Structured JSON logging via structlog.

Every log line is a single JSON object with at least the fields:

    {"trace_id": ..., "event": ..., "level": ..., "target_server": ... (optional), ...}

``trace_id`` and ``target_server`` are propagated through contextvars so that
callers do not need to thread them manually.
"""

from __future__ import annotations

import logging
import sys
from contextvars import ContextVar

import structlog

# Request-scoped trace id (set by the HTTP middleware).
trace_id_ctx_var: ContextVar[str | None] = ContextVar("trace_id", default=None)


def _add_trace_id(logger, method_name: str, event_dict: dict) -> dict:
    """Inject ``trace_id`` from contextvar into every log record."""
    if "trace_id" not in event_dict:
        trace_id = trace_id_ctx_var.get()
        if trace_id is not None:
            event_dict["trace_id"] = trace_id
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    """Configure structlog to emit JSON lines on stdout."""
    log_level = getattr(logging, level.upper(), logging.INFO)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            _add_trace_id,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )
