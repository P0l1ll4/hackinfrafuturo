"""Logging estructurado compartido (JSONL en disco + stderr) para todos los módulos y tools."""

from __future__ import annotations

import contextlib
import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB por archivo
LOG_BACKUP_COUNT = 3


class JsonLineFormatter(logging.Formatter):
    """Formatea cada registro como una línea JSON estructurada (JSONL)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "level": record.levelname,
            "component": record.name,
            "event": getattr(record, "event", "log"),
            "message": record.getMessage(),
        }

        context = getattr(record, "context", None)
        if isinstance(context, dict) and context:
            payload["context"] = context

        if record.exc_info:
            exc_type, exc_value, _ = record.exc_info
            payload["error"] = {
                "type": exc_type.__name__ if exc_type else "Exception",
                "message": str(exc_value) if exc_value else "",
                "traceback": self.formatException(record.exc_info),
            }

        return json.dumps(payload, ensure_ascii=False, default=str)


def _close_and_clear_handlers(target_logger: logging.Logger) -> None:
    for handler in list(target_logger.handlers):
        target_logger.removeHandler(handler)
        with contextlib.suppress(Exception):
            handler.close()


def configure_logging(
    logs_dir: Path,
    *,
    level: str = "INFO",
    emit_stderr: bool = True,
) -> Path:
    """Configura logs persistentes en `logs_dir/app.log` y `logs_dir/errors.log`."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    resolved_level = getattr(logging, level.strip().upper(), logging.INFO)

    app_logger = logging.getLogger("app")
    app_logger.setLevel(resolved_level)
    app_logger.propagate = False
    _close_and_clear_handlers(app_logger)

    json_formatter = JsonLineFormatter()

    app_handler = RotatingFileHandler(
        logs_dir / "app.log",
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    app_handler.setLevel(resolved_level)
    app_handler.setFormatter(json_formatter)
    app_logger.addHandler(app_handler)

    errors_handler = RotatingFileHandler(
        logs_dir / "errors.log",
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    errors_handler.setLevel(logging.WARNING)
    errors_handler.setFormatter(json_formatter)
    app_logger.addHandler(errors_handler)

    if emit_stderr:
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setLevel(resolved_level)
        stderr_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        app_logger.addHandler(stderr_handler)

    return logs_dir


def log_event(
    target_logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    *,
    exc_info: bool = False,
    **context: Any,
) -> None:
    """Registra un evento estructurado con contexto tipado."""
    target_logger.log(
        level,
        message,
        exc_info=exc_info,
        extra={"event": event, "context": context},
    )
