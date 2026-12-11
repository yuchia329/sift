"""JSON logging to stdout (journald) with secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
import time
import traceback
from collections.abc import Callable, Iterable
from typing import Any

_TOKEN_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),
)


class RedactingFilter(logging.Filter):
    """Masks bearer tokens, Anthropic keys and the configured secrets in every record."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 8]

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        for pattern in _TOKEN_PATTERNS:
            text = pattern.sub("[redacted]", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.getMessage())
        record.args = ()
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            record.fields = {
                k: self._redact(v) if isinstance(v, str) else v for k, v in fields.items()
            }
        if record.exc_info and record.exc_info[1] is not None:
            described = describe_exception(record.exc_info[1], self._redact)
            record.sift_exc = described
            record.exc_text = described  # what any other formatter would print
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info and record.exc_info[1] is not None:
            # Never record.exc_text: another handler may have cached the full traceback there.
            payload["exc"] = getattr(record, "sift_exc", None) or describe_exception(
                record.exc_info[1]
            )
        return json.dumps(payload, default=str)


class OperatorError(RuntimeError):
    """An error whose message SIFT wrote for the operator (never email text): logged as is."""


# Exception messages can quote email text, a search query or a token, so a logged exception
# shows its type and where it happened. Only these types keep their message, because it
# names a file, a network failure or a database problem rather than content.
_MESSAGE_SAFE_TYPES: tuple[type[BaseException], ...] = (
    OperatorError,
    OSError,  # includes ConnectionError and TimeoutError
    sqlite3.Error,
    AttributeError,
    ImportError,
    NotImplementedError,
)
_MESSAGE_SAFE_MODULES = ("httpx", "httpcore", "ssl")
_MAX_MESSAGE = 300
_MAX_FRAMES = 15


def describe_exception(exc: BaseException, redact: Callable[[str], str] | None = None) -> str:
    """A traceback without exception messages (except for the safe types above)."""
    lines: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if lines:
            lines.append("caused by:")
        kind = type(current)
        name = (
            kind.__qualname__
            if kind.__module__ == "builtins"
            else (f"{kind.__module__}.{kind.__qualname__}")
        )
        message = "(message withheld)"
        if isinstance(current, _MESSAGE_SAFE_TYPES) or kind.__module__.startswith(
            _MESSAGE_SAFE_MODULES
        ):
            text = " ".join(str(current).split())[:_MAX_MESSAGE]
            message = (redact(text) if redact else text) or "(no message)"
        lines.append(f"{name}: {message}")
        for frame in traceback.extract_tb(current.__traceback__)[-_MAX_FRAMES:]:
            lines.append(f"  at {_short_path(frame.filename)}:{frame.lineno} in {frame.name}")
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return "\n".join(lines)


def _short_path(filename: str) -> str:
    for marker in ("/site-packages/", "/src/", "/lib/python"):
        if marker in filename:
            return filename.rsplit(marker, 1)[1]
    return filename.rsplit("/", 2)[-1] if "/" in filename else filename


def setup_logging(level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactingFilter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers[:] = []
        logger.propagate = True
    # httpx logs every request URL at INFO (one line per fetched email during a sync).
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def log_fields(**fields: Any) -> dict[str, Any]:
    """`logger.info("msg", extra=log_fields(a=1))`."""
    return {"fields": fields}
