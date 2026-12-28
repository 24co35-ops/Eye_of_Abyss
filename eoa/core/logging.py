"""Structured JSON logger with automatic case_id correlation via contextvars."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional
from uuid import UUID

_CASE_ID_VAR: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "eoa_case_id", default=None
)


def set_case_id(case_id: Optional[str | UUID]) -> contextvars.Token[Optional[str]]:
    """Bind case_id to the current async/thread execution context."""
    val = str(case_id) if case_id is not None else None
    return _CASE_ID_VAR.set(val)


def get_case_id() -> Optional[str]:
    """Return the active correlated case_id, if bound."""
    return _CASE_ID_VAR.get()


@contextmanager
def bind_case_id(case_id: Optional[str | UUID]) -> Iterator[None]:
    """Context manager ensuring case_id is attached to all logs inside the block."""
    token = set_case_id(case_id)
    try:
        yield
    finally:
        _CASE_ID_VAR.reset(token)


class CaseCorrelatedJSONFormatter(logging.Formatter):
    """Formats every log record as single-line JSON with a `case_id` correlation field."""

    _RESERVED_KEYS = {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "message",
    }

    def format(self, record: logging.LogRecord) -> str:
        record_case_id = getattr(record, "case_id", None) or get_case_id()
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "case_id": str(record_case_id) if record_case_id is not None else None,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        for key, value in record.__dict__.items():
            if key not in self._RESERVED_KEYS and key != "case_id" and not key.startswith("_"):
                payload[key] = value

        return json.dumps(payload, default=str)


def get_case_logger(name: str = "eoa", level: int = logging.INFO) -> logging.Logger:
    """Return a JSON-formatted logger that emits case_id on every line to stderr."""
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(level)
        handler.setFormatter(CaseCorrelatedJSONFormatter())
        logger.addHandler(handler)
    logger.propagate = False
    return logger

