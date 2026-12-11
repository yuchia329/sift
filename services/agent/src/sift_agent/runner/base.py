"""The interface between the turn manager and an LLM runner (Claude or the fake)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

Phase = Literal["starting", "thinking", "writing", "tool", "retrying"]
RunStatus = Literal["completed", "cancelled", "failed"]


class ErrorCode(StrEnum):
    RATE_LIMITED = "rate_limited"
    AUTH_FAILED = "auth_failed"
    BILLING = "billing"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    INVALID_REQUEST = "invalid_request"
    REFUSED = "refused"
    MAX_TURNS = "max_turns"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    # Internal only: resuming failed because the transcript is gone. The turn manager
    # retries once without resume; clients never see this code.
    SESSION_NOT_FOUND = "session_not_found"
    INTERNAL = "internal"


RETRYABLE_CODES = frozenset(
    {
        ErrorCode.RATE_LIMITED,
        ErrorCode.UPSTREAM_UNAVAILABLE,
        ErrorCode.TIMEOUT,
        ErrorCode.INTERRUPTED,
        ErrorCode.INTERNAL,
    }
)

DEFAULT_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.RATE_LIMITED: "Claude usage limit reached.",
    ErrorCode.AUTH_FAILED: (
        "The server's Claude login failed. Run `claude setup-token`, update"
        " /etc/sift/sift.env, and restart the service."
    ),
    ErrorCode.BILLING: "Claude refused the request for a billing reason. Check the plan.",
    ErrorCode.UPSTREAM_UNAVAILABLE: "Claude is temporarily unavailable.",
    ErrorCode.INVALID_REQUEST: "Claude rejected the request.",
    ErrorCode.REFUSED: "Claude declined to answer this.",
    ErrorCode.MAX_TURNS: "The agent hit its step limit before finishing.",
    ErrorCode.TIMEOUT: "The reply took too long and was stopped.",
    ErrorCode.INTERRUPTED: "The server restarted while replying.",
    ErrorCode.SESSION_NOT_FOUND: "The conversation transcript was not found.",
    ErrorCode.INTERNAL: "Something went wrong on the server.",
}


@dataclass(frozen=True, slots=True)
class RunError:
    code: ErrorCode
    message: str
    retryable: bool
    resets_at: datetime | None = None

    @classmethod
    def of(
        cls, code: ErrorCode, message: str | None = None, resets_at: datetime | None = None
    ) -> RunError:
        return cls(
            code=code,
            message=message or DEFAULT_MESSAGES[code],
            retryable=code in RETRYABLE_CODES,
            resets_at=resets_at,
        )


@dataclass(frozen=True, slots=True)
class RateLimitSnapshot:
    status: str  # allowed | allowed_warning | rejected
    resets_at: datetime | None
    rate_limit_type: str | None
    utilization: float | None
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0


@dataclass(frozen=True, slots=True)
class RunDiagnostics:
    """From the CLI's init message: proves which tools the agent had (only the allowlist)."""

    tools: tuple[str, ...] | None = None
    api_key_source: str | None = None
    model: str | None = None
    cli_version: str | None = None


class Toolkit(Protocol):
    """In-process tools for one turn (M2: the mail tools). Runners stay tool-agnostic."""

    allowed_tools: tuple[str, ...]  # explicit mcp__sift__* names; nothing else is allowed

    def mcp_servers(self, tz_name: str) -> dict[str, Any]:
        """SDK MCP server configs for one turn (tools render dates in this time zone)."""
        ...

    def describe(self, name: str, args: dict[str, Any] | None) -> str:
        """A short status line for the app, e.g. 'Searching email for “lease”'."""
        ...

    def prompt_section(self) -> str:
        """System-prompt lines that explain the tools."""
        ...

    async def call(self, name: str, args: dict[str, Any], tz_name: str = "UTC") -> str:
        """Run one tool directly (the fake runner uses this)."""
        ...


@dataclass(frozen=True, slots=True)
class RunRequest:
    prompt: str  # full prompt: optional history preamble + <context> block + user text
    user_text: str  # what the user typed (the fake runner reads its commands here)
    system_prompt: str
    resume_session_id: str | None
    model: str
    effort: str
    max_agent_steps: int
    timeout_s: float
    client_tz: str = "UTC"
    toolkit: Toolkit | None = None  # None: the agent has no tools at all


@dataclass(frozen=True, slots=True)
class RunOutcome:
    status: RunStatus
    text: str
    session_id: str | None = None
    error: RunError | None = None
    stop_reason: str | None = None
    usage: Usage | None = None
    cost_usd: float | None = None  # what the API would have cost; informational only
    duration_ms: int | None = None
    num_turns: int | None = None
    diagnostics: RunDiagnostics | None = None


class RunSink(Protocol):
    """Callbacks from a running agent. All are synchronous and must not block."""

    def on_session(self, session_id: str) -> None: ...

    def on_status(self, phase: Phase, detail: str | None = None) -> None: ...

    def on_text(self, delta: str) -> None: ...

    def on_rate_limit(self, snapshot: RateLimitSnapshot) -> None: ...


class AgentRunner(Protocol):
    name: str

    async def self_check(self) -> str | None:
        """Cheap startup check that uses no quota. Returns the CLI version if known."""
        ...

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        """Run one turn. Returns (never raises for model or transport errors) a cancelled
        outcome soon after `cancel` is set, keeping the text produced so far."""
        ...

    def session_exists(self, session_id: str) -> bool: ...

    def delete_session_files(self, session_id: str) -> None: ...
