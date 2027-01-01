"""Structured, secret-redacting application logging."""
from __future__ import annotations

import json
import logging
import logging.handlers
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent.redaction import redact_text


class RedactingJsonFormatter(logging.Formatter):
    """Emit one JSON object per line, redacting messages and exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", record.name),
            "message": redact_text(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# Third-party loggers that are too chatty at INFO to keep the diagnostic log
# readable. They stay at WARNING so real problems still surface.
_NOISY_LOGGERS = (
    "uvicorn.access", "httpcore", "httpx", "urllib3", "asyncio", "websockets",
    "python_multipart", "multipart", "watchfiles", "comtypes", "PIL",
    "matplotlib", "charset_normalizer", "urllib3.connectionpool",
)


def configure_logging(
    log_dir: Optional[Path] = None,
    *,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 5,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure a single rotating UTF-8 JSONL sink; safe to call repeatedly.

    The same redacting sink is attached to both the ``voiceassistant`` logger and
    the *root* logger, so every module logger created with
    ``logging.getLogger(__name__)`` (``agent.*``, ``mobile_api.*``, ``ui.*``,
    ``tools.*`` …) is captured in ``history/logs/voiceassistant.jsonl`` for later
    diagnosis — not just loggers explicitly named ``voiceassistant.*``.
    """
    logger = logging.getLogger("voiceassistant")
    logger.setLevel(level)
    logger.propagate = False
    if any(getattr(handler, "_voiceassistant_sink", False) for handler in logger.handlers):
        return logger

    destination = Path(log_dir) if log_dir is not None else (
        Path(__file__).resolve().parents[1] / "history" / "logs"
    )
    log_path = destination / "voiceassistant.jsonl"
    try:
        destination.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
            delay=True,
        )
    except OSError:
        handler = logging.StreamHandler()

    handler._voiceassistant_sink = True
    handler.setFormatter(RedactingJsonFormatter())
    handler.setLevel(level)
    logger.addHandler(handler)

    # Capture every module logger by routing the root logger into the same sink.
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(h, "_voiceassistant_sink", False) for h in root.handlers):
        root.addHandler(handler)

    # Keep chatty third-party loggers from drowning the diagnostic signal.
    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)

    logger.info(
        "Logging configured at %s", log_path,
        extra={"event": "observability.configured"},
    )
    return logger
