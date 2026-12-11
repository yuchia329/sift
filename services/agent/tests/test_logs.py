"""JSON logs: secrets are masked, and exceptions are logged without their message text."""

from __future__ import annotations

import io
import json
import logging
import sqlite3

from sift_agent.logs import JsonFormatter, RedactingFilter, describe_exception, log_fields


def test_secrets_and_tokens_are_masked_in_messages_and_fields() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactingFilter(["configured-secret-value"]))
    logger = logging.getLogger("sift_agent.test_logs.redact")
    logger.addHandler(handler)
    try:
        logger.warning(
            "header was Bearer abc.def-123 and key sk-ant-api03-xyz",
            extra=log_fields(detail="configured-secret-value leaked", count=3),
        )
    finally:
        logger.removeHandler(handler)
    record = json.loads(stream.getvalue())
    assert record["msg"] == "header was [redacted] and key [redacted]"
    assert record["detail"] == "[redacted] leaked" and record["count"] == 3


def capture_exception(exc: BaseException) -> dict[str, object]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactingFilter(["configured-secret-value"]))
    logger = logging.getLogger("sift_agent.test_logs.exc")
    logger.addHandler(handler)
    try:
        try:
            raise exc
        except BaseException:
            logger.exception("something failed")
    finally:
        logger.removeHandler(handler)
    return json.loads(stream.getvalue())


def test_exception_messages_are_withheld() -> None:
    record = capture_exception(ValueError("invalid literal: 'Dear Alex, your lease…'"))
    exc = str(record["exc"])
    assert exc.startswith("ValueError: (message withheld)")
    assert "lease" not in exc
    assert "test_logs.py" in exc and "in capture_exception" in exc


def test_safe_exception_messages_are_kept_and_redacted() -> None:
    record = capture_exception(OSError("cannot open configured-secret-value/file"))
    assert str(record["exc"]).startswith("OSError: cannot open [redacted]/file")
    record = capture_exception(sqlite3.OperationalError("database is locked"))
    assert str(record["exc"]).startswith("sqlite3.OperationalError: database is locked")


def test_chained_exceptions_show_each_cause() -> None:
    try:
        try:
            raise KeyError("subject: secret plans")
        except KeyError as inner:
            raise RuntimeError("wrapped: secret plans") from inner
    except RuntimeError as outer:
        text = describe_exception(outer)
    assert "secret plans" not in text
    assert text.splitlines()[0] == "RuntimeError: (message withheld)"
    assert "caused by:" in text and "KeyError: (message withheld)" in text
