"""LLM runners: the real Claude runner and a scripted fake for tests and app development."""

from __future__ import annotations

from ..config import Settings
from .base import AgentRunner


def build_runner(settings: Settings) -> AgentRunner:
    if settings.runner == "fake":
        from .fake import FakeRunner

        return FakeRunner(words_per_second=settings.fake_words_per_second)
    from .claude import ClaudeRunner

    return ClaudeRunner(settings)
