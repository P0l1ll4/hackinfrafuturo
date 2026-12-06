"""Logging estructurado (JSONL en disco + stderr) para diagnóstico y manejo de errores del worker."""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB por archivo
LOG_BACKUP_COUNT = 3


class JsonLineFormatter(logging.Formatter):
    """Formatea cada registro como una línea JSON estructurada (JSONL)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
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
        try:
            handler.close()
        except Exception:
            pass


def configure_worker_logging(
    data_dir: Path,
    *,
    level: str | None = None,
    emit_stderr: bool = True,
) -> Path:
    """Configura logs persistentes en `data/logs/worker.log` y `data/logs/errors.log`."""
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    resolved_level_name = (level or os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    resolved_level = getattr(logging, resolved_level_name, logging.INFO)

    worker_logger = logging.getLogger("worker")
    worker_logger.setLevel(resolved_level)
    worker_logger.propagate = False
    _close_and_clear_handlers(worker_logger)

    json_formatter = JsonLineFormatter()

    worker_log_file = logs_dir / "worker.log"
    worker_file_handler = RotatingFileHandler(
        worker_log_file,
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    worker_file_handler.setLevel(resolved_level)
    worker_file_handler.setFormatter(json_formatter)
    worker_logger.addHandler(worker_file_handler)

    errors_log_file = logs_dir / "errors.log"
    error_file_handler = RotatingFileHandler(
        errors_log_file,
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    error_file_handler.setLevel(logging.WARNING)
    error_file_handler.setFormatter(json_formatter)
    worker_logger.addHandler(error_file_handler)

    if emit_stderr:
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setLevel(resolved_level)
        stderr_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        worker_logger.addHandler(stderr_handler)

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
