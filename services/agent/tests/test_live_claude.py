"""Real Claude runs on the owner's subscription. Opt-in only: `make agent-live`.

Requires SIFT_LIVE=1 and CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`). Each test
sends a few tiny messages. All Claude Code files go to services/agent/.data/live, never
to ~/.claude.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from sift_agent.config import enforce_claude_auth_env
from sift_agent.prompting import system_prompt
from sift_agent.runner.base import RunRequest
from sift_agent.runner.claude import ClaudeRunner

from .conftest import make_settings
from .test_claude_mapping import RecordingSink

pytestmark = [pytest.mark.live, pytest.mark.anyio, pytest.mark.timeout(300)]

LIVE_DATA = Path(__file__).resolve().parents[1] / ".data" / "live"
# Read at import time: the autouse fixture in conftest clears SIFT_* and CLAUDE_CODE_* vars.
LIVE_ENABLED = os.environ.get("SIFT_LIVE") == "1"
OAUTH_TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
LIVE_MODEL = os.environ.get("SIFT_LIVE_MODEL", "claude-opus-5-5")


@pytest.fixture
def live_runner(monkeypatch: pytest.MonkeyPatch) -> ClaudeRunner:
    if not LIVE_ENABLED or not OAUTH_TOKEN:
        pytest.skip("live tests need SIFT_LIVE=1 and CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH_TOKEN)
    settings = make_settings(LIVE_DATA.parent, runner="claude", data_dir=LIVE_DATA)
    enforce_claude_auth_env(settings, os.environ)  # same guard as production
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    settings.claude_config_dir.mkdir(parents=True, exist_ok=True)
    return ClaudeRunner(settings)


def request(prompt: str, resume: str | None = None) -> RunRequest:
    return RunRequest(
        prompt=prompt,
        user_text=prompt,
        system_prompt=system_prompt(),
        resume_session_id=resume,
        model=LIVE_MODEL,
        effort="low",
        max_agent_steps=2,
        timeout_s=120,
    )


async def test_pong_no_tools_subscription_and_resume(live_runner: ClaudeRunner) -> None:
    sink = RecordingSink()
    first = await live_runner.run(
        request("Reply with exactly the word: pong"), sink, asyncio.Event()
    )
    assert first.status == "completed", first.error
    assert "pong" in first.text.lower()
    assert sink.texts().strip() != ""
    assert first.diagnostics is not None
    assert first.diagnostics.tools == ()  # the agent has no tools at all
    assert first.diagnostics.api_key_source == "none"  # billed to the subscription
    assert first.session_id and live_runner.session_exists(first.session_id)

    second = await live_runner.run(
        request(
            "What single word did you just reply with? Answer with that word only.",
            resume=first.session_id,
        ),
        RecordingSink(),
        asyncio.Event(),
    )
    assert second.status == "completed", second.error
    assert "pong" in second.text.lower()
    live_runner.delete_session_files(first.session_id)


async def test_cancel_after_first_delta(live_runner: ClaudeRunner) -> None:
    cancel = asyncio.Event()

    class CancelOnFirstText(RecordingSink):
        def on_text(self, delta: str) -> None:
            super().on_text(delta)
            cancel.set()

    outcome = await live_runner.run(
        request("Count from 1 to 300, one number per line."), CancelOnFirstText(), cancel
    )
    assert outcome.status == "cancelled"
    assert outcome.text  # keeps what was streamed before Stop
    assert "300" not in outcome.text
    if outcome.session_id:
        live_runner.delete_session_files(outcome.session_id)
