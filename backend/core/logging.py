"""Structured JSON logging with secret redaction.

Every log record passes through ``redact`` before it is written: registered secret
values (all configured API keys, passwords, tokens) and common credential patterns
in URLs and headers are replaced with ``***``. Redaction applies to the message,
structured extras and exception tracebacks.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from datetime import UTC, datetime
from typing import Any

REDACTED = "***"

_PATTERNS = [
    # query-string credentials: apikey=..., apiKey=..., token=..., api_key=..., key=...
    re.compile(
        r"(?i)((?:api[_-]?key|apikey|token|access[_-]?token|secret|password|key)=)[^&\s\"']+"
    ),
    # authorization headers
    re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic|token)?\s*)[^\s'\",}]+"),
    re.compile(
        r"(?i)((?:apca-api-key-id|apca-api-secret-key|x-finnhub-token)['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"
    ),
    # credentials embedded in connection URLs: scheme://user:password@host
    re.compile(r"(?i)([a-z0-9+]+://[^:/@\s]+:)[^@\s]+(@)"),
]

_secret_lock = threading.Lock()
_secret_values: set[str] = set()


def register_secrets(values: list[str] | set[str]) -> None:
    """Register literal secret values that must never be logged."""
    with _secret_lock:
        _secret_values.update(v for v in values if v and len(v) >= 4)


def clear_registered_secrets() -> None:
    with _secret_lock:
        _secret_values.clear()


def redact(text: str) -> str:
    if not text:
        return text
    with _secret_lock:
        secrets_snapshot = sorted(_secret_values, key=len, reverse=True)
    for secret in secrets_snapshot:
        if secret in text:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        if pattern.groups == 2:
            text = pattern.sub(lambda m: f"{m.group(1)}{REDACTED}{m.group(2)}", text)
        else:
            text = pattern.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    return text


_RESERVED = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys()) | {
    "message",
    "asctime",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        text = json.dumps(payload, default=str)
        return redact(text)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-8s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def configure_logging(level: str = "INFO", json_output: bool = True) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Third-party HTTP loggers can print full URLs; keep them quiet and redacted.
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
