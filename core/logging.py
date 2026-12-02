"""Structured JSON logging with per-turn correlation ids.

Every log line is a single JSON object so the diagnostics panel can tail the
log without regexes, and so a barge-in can be reconstructed end-to-end from one
correlation id. Windows-specific console encoding issues are avoided by always
writing ASCII-safe JSON (``ensure_ascii=True``).
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

correlation_id: ContextVar[str | None] = ContextVar("vespera_correlation_id", default=None)

_STDLIB_ATTRS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
        "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
        "pathname", "process", "processName", "relativeCreated", "stack_info",
        "thread", "threadName", "taskName",
    }
)
_EXTRA_WHITELIST = frozenset(
    {"event", "subsystem", "turn_id", "latency_ms", "vram_mb", "fps", "reason", "language"}
)


def new_correlation_id() -> str:
    return uuid.uuid4().hex


@contextmanager
def correlation_scope(cid: str | None = None) -> Iterator[str]:
    """Bind a correlation id for the duration of a block (nested-safe)."""

    value = cid or new_correlation_id()
    token = correlation_id.set(value)
    try:
        yield value
    finally:
        correlation_id.reset(token)


class JsonFormatter(logging.Formatter):
    """Render log records as one-line JSON."""

    def __init__(self, *, service: str = "vespera", static_fields: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.service = service
        self.static_fields = dict(static_fields or {})

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "service": self.service,
        }
        cid = correlation_id.get()
        if cid:
            payload["correlation_id"] = cid
        for key, value in self.static_fields.items():
            payload.setdefault(key, value)

        for key, value in record.__dict__.items():
            if key in _STDLIB_ATTRS or key.startswith("_") or key in payload:
                continue
            if key in _EXTRA_WHITELIST or key not in _STDLIB_ATTRS:
                try:
                    json.dumps(value)
                    payload[key] = value
                except (TypeError, ValueError):
                    payload[key] = repr(value)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=True, default=str)


class HumanFormatter(logging.Formatter):
    """Compact console formatter for developers (no JSON noise)."""

    def format(self, record: logging.LogRecord) -> str:
        cid = correlation_id.get()
        prefix = f"[{cid[:8]}] " if cid else ""
        return f"{self.formatTime(record, '%H:%M:%S')} {record.levelname:<7} {prefix}{record.getMessage()}"


_CONFIGURED = "_vespera_configured"


def configure_logging(
    level: str = "INFO",
    *,
    json_output: bool = True,
    log_file: str | Path | None = None,
    service: str = "vespera",
    force: bool = False,
) -> logging.Logger:
    """Configure the root logger once. Safe to call from tests when ``force=True``."""

    root = logging.getLogger()
    if getattr(root, _CONFIGURED, False) and not force:
        return root

    for handler in list(root.handlers):
        root.removeHandler(handler)

    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    formatter: logging.Formatter = (
        JsonFormatter(service=service) if json_output else HumanFormatter()
    )

    stream = logging.StreamHandler(stream=sys.stdout)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    if log_file is not None:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    setattr(root, _CONFIGURED, True)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    return root
