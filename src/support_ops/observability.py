"""Structured logging without secrets or unnecessary personal data."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from .config import Settings
from .utils import mask_sensitive, utcnow_iso


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": utcnow_iso(),
            "level": record.levelname,
            "logger": record.name,
            "message": mask_sensitive(record.getMessage(), 1000),
        }
        for key in ("event", "task_id", "trace_id", "worker", "tool", "latency_ms", "step"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class HumanFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = f"{self.formatTime(record)} {record.levelname} {record.name}: {record.getMessage()}"
        extras = {
            key: getattr(record, key)
            for key in ("event", "task_id", "trace_id", "worker", "tool", "latency_ms", "step")
            if getattr(record, key, None) is not None
        }
        return base + (f" {extras}" if extras else "")


_CONFIGURED = False


def configure_logging(settings: Settings) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if settings.log_json else HumanFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(settings.log_level.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("chromadb").setLevel(logging.WARNING)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def log_event(
    logger: logging.Logger,
    event: str,
    message: str,
    *,
    task_id: str | None = None,
    trace_id: str | None = None,
    worker: str | None = None,
    tool: str | None = None,
    latency_ms: float | None = None,
    step: int | None = None,
    level: int = logging.INFO,
) -> None:
    logger.log(
        level,
        message,
        extra={
            "event": event,
            "task_id": task_id,
            "trace_id": trace_id,
            "worker": worker,
            "tool": tool,
            "latency_ms": latency_ms,
            "step": step,
        },
    )
