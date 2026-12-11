"""Startup must either come up or fail cleanly (so systemd can restart it), never hang."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

import pytest

from sift_agent.app import create_app
from sift_agent.logs import JsonFormatter
from sift_agent.runner.fake import FakeRunner

from .conftest import make_settings


def _non_daemon_threads() -> set[str]:
    return {
        t.name for t in threading.enumerate() if t is not threading.main_thread() and not t.daemon
    }


def test_a_damaged_mail_index_does_not_stop_the_service(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings.index_path.parent.mkdir(parents=True, exist_ok=True)
    settings.index_path.write_bytes(b"half-copied or damaged index " * 100)
    app = create_app(settings, runner=FakeRunner())

    async def run() -> object:
        async with app.router.lifespan_context(app):
            return app.state.mail_source()

    assert asyncio.run(run()) is None  # running, just without mail tools


class _BrokenRunner(FakeRunner):
    async def self_check(self) -> str | None:
        raise ValueError("Subject: a private email subject")


def test_a_failed_startup_closes_everything_and_hides_the_message(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = _non_daemon_threads()
    app = create_app(make_settings(tmp_path), runner=_BrokenRunner())

    async def run() -> None:
        async with app.router.lifespan_context(app):
            pass

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as raised:
        asyncio.run(run())
    assert "private email" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert _non_daemon_threads() <= before  # the store's worker thread is gone
    record = next(r for r in caplog.records if r.getMessage() == "startup failed")
    logged = json.loads(JsonFormatter().format(record))
    assert logged["exc"].startswith("ValueError: (message withheld)")
    assert "private email" not in json.dumps(logged)
