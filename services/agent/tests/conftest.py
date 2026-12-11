from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from sift_agent.app import create_app
from sift_agent.config import Settings
from sift_agent.runner.fake import FakeRunner
from sift_agent.store import Store

TOKEN = "test-token-" + "x" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own SIFT_/Claude variables out of the tests."""
    for name in list(os.environ):
        if name.startswith(("SIFT_", "ANTHROPIC_", "CLAUDE_CODE_")):
            monkeypatch.delenv(name, raising=False)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "api_token": TOKEN,
        "data_dir": tmp_path / "data",
        "runner": "fake",
        "fake_words_per_second": 2000,
        "max_concurrent_turns": 2,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    db = await Store.open(tmp_path / "test.db")
    yield db
    await db.close()


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner(words_per_second=2000)


@pytest.fixture
async def client(settings: Settings, runner: FakeRunner) -> AsyncIterator[httpx.AsyncClient]:
    """In-process client with the app's lifespan running and a valid token."""
    app = create_app(settings, runner=runner)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://sift.test", headers=AUTH
        ) as http:
            http.app = app  # type: ignore[attr-defined]
            yield http


@dataclass
class SseEvent:
    event: str
    data: dict[str, Any]
    id: int


@dataclass
class SseParse:
    events: list[SseEvent] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)


def parse_sse(body: str) -> SseParse:
    parsed = SseParse()
    for block in body.replace("\r\n", "\n").split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.split("\n"):
            if not line:
                continue
            if line.startswith(":"):
                parsed.comments.append(line[1:].strip())
                continue
            name, _, value = line.partition(":")
            fields[name] = value[1:] if value.startswith(" ") else value
        if "data" in fields:
            parsed.events.append(
                SseEvent(
                    event=fields.get("event", "message"),
                    data=json.loads(fields["data"]),
                    id=int(fields["id"]),
                )
            )
    return parsed


def turn_body(text: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "text": text,
        "client_message_id": str(uuid.uuid4()),
        "client_context": {
            "tz": "America/Los_Angeles",
            "now": "2026-12-05T13:04:05.123-08:00",
            "locale": "en_US",
        },
    }
    body.update(overrides)
    return body


def new_id() -> str:
    return str(uuid.uuid4())
