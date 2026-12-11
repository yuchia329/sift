"""Claude runner logic, tested with the Agent SDK's own message types (no CLI, no quota)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ProcessError,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
)
from claude_agent_sdk.types import RateLimitInfo, StreamEvent

from sift_agent.runner.base import ErrorCode, RateLimitSnapshot, RunRequest
from sift_agent.runner.claude import ClaudeRunner, deny_unlisted_tools
from sift_agent.runner.mapping import TurnMapper

from .conftest import make_settings

SESSION = "0b6c1f7e-1111-4222-8333-944455556666"


class RecordingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def on_session(self, session_id: str) -> None:
        self.calls.append(("session", session_id))

    def on_status(self, phase: str, detail: str | None = None) -> None:
        self.calls.append(("status", (phase, detail)))

    def on_text(self, delta: str) -> None:
        self.calls.append(("text", delta))

    def on_rate_limit(self, snapshot: RateLimitSnapshot) -> None:
        self.calls.append(("rate_limit", snapshot))

    def texts(self) -> str:
        return "".join(value for kind, value in self.calls if kind == "text")

    def kinds(self, kind: str) -> list[Any]:
        return [value for k, value in self.calls if k == kind]


def init(tools: list[str] | None = None) -> SystemMessage:
    return SystemMessage(
        subtype="init",
        data={
            "type": "system",
            "subtype": "init",
            "session_id": SESSION,
            "tools": tools if tools is not None else [],
            "apiKeySource": "none",
            "model": "claude-opus-5-5",
            "claude_code_version": "2.1.337",
        },
    )


def stream(event: dict[str, Any]) -> StreamEvent:
    return StreamEvent(uuid="u", session_id=SESSION, event=event)


def block_start(kind: str, **extra: Any) -> StreamEvent:
    return stream(
        {"type": "content_block_start", "index": 0, "content_block": {"type": kind, **extra}}
    )


def text_delta(text: str) -> StreamEvent:
    return stream(
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}
    )


def assistant(*texts: str, error: str | None = None, model: str = "claude-opus-5-5"):
    return AssistantMessage(
        content=[TextBlock(text=t) for t in texts],
        model=model,
        error=error,  # type: ignore[arg-type]
    )


def result(
    *,
    is_error: bool = False,
    subtype: str = "success",
    stop_reason: str | None = "end_turn",
    api_error_status: int | None = None,
    errors: list[str] | None = None,
    terminal_reason: str | None = None,
    text: str | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1234,
        duration_api_ms=1000,
        is_error=is_error,
        num_turns=1,
        session_id=SESSION,
        stop_reason=stop_reason,
        total_cost_usd=0.01,
        usage={
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 0,
        },
        result=text,
        errors=errors,
        api_error_status=api_error_status,
        terminal_reason=terminal_reason,
    )


def run_mapper(*messages: Any) -> tuple[TurnMapper, RecordingSink]:
    sink = RecordingSink()
    mapper = TurnMapper(sink)
    for message in messages:
        mapper.feed(message)
    return mapper, sink


def test_happy_path_streams_and_completes() -> None:
    mapper, sink = run_mapper(
        init(),
        block_start("thinking"),
        block_start("text"),
        text_delta("Hel"),
        text_delta("lo"),
        assistant("Hello"),
        result(text="Hello"),
    )
    assert sink.kinds("session") == [SESSION]
    assert sink.kinds("status") == [("thinking", None), ("writing", None)]
    assert sink.texts() == "Hello"  # the final AssistantMessage adds nothing twice
    outcome = mapper.outcome()
    assert outcome.status == "completed"
    assert outcome.text == "Hello"
    assert outcome.session_id == SESSION
    assert outcome.usage is not None and outcome.usage.cache_read_input_tokens == 100
    assert outcome.diagnostics is not None
    assert outcome.diagnostics.tools == ()
    assert outcome.diagnostics.api_key_source == "none"


def test_without_partial_events_text_still_arrives() -> None:
    mapper, sink = run_mapper(init(), assistant("All at once"), result())
    assert sink.texts() == "All at once"
    assert mapper.outcome().text == "All at once"


def test_missing_suffix_is_filled_in() -> None:
    mapper, sink = run_mapper(
        init(), block_start("text"), text_delta("Hello"), assistant("Hello world"), result()
    )
    assert sink.texts() == "Hello world"


def test_text_blocks_across_messages_are_separated_consistently() -> None:
    mapper, sink = run_mapper(
        init(),
        block_start("text"),
        text_delta("Let me check."),
        assistant("Let me check."),
        block_start("tool_use", name="mcp__sift__search"),
        block_start("text"),
        text_delta("Found it."),
        assistant("Found it."),
        result(),
    )
    assert ("tool", "search") in sink.kinds("status")  # no toolkit: the bare tool name
    assert sink.texts() == "Let me check.\n\nFound it."
    assert mapper.outcome().text == "Let me check.\n\nFound it."


def test_rate_limit_rejection() -> None:
    resets = int(datetime(2026, 12, 5, 23, 0, tzinfo=UTC).timestamp())
    mapper, sink = run_mapper(
        init(),
        RateLimitEvent(
            rate_limit_info=RateLimitInfo(
                status="rejected", resets_at=resets, rate_limit_type="five_hour"
            ),
            uuid="u",
            session_id=SESSION,
        ),
        assistant("API Error: rate limited", error="rate_limit", model="<synthetic>"),
        result(is_error=True, api_error_status=429),
    )
    assert sink.texts() == ""  # the synthetic error notice is not shown as a reply
    snapshot = sink.kinds("rate_limit")[0]
    assert snapshot.status == "rejected"
    outcome = mapper.outcome()
    assert outcome.status == "failed"
    assert outcome.error is not None
    assert outcome.error.code is ErrorCode.RATE_LIMITED
    assert outcome.error.resets_at == datetime(2026, 12, 5, 23, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("messages", "code"),
    [
        ([assistant("x", error="authentication_failed")], ErrorCode.AUTH_FAILED),
        (
            [],
            ErrorCode.AUTH_FAILED,
        ),
        ([assistant("x", error="billing_error")], ErrorCode.BILLING),
        ([assistant("x", error="server_error")], ErrorCode.UPSTREAM_UNAVAILABLE),
        ([assistant("x", error="invalid_request")], ErrorCode.INVALID_REQUEST),
    ],
)
def test_assistant_error_kinds(messages: list[Any], code: ErrorCode) -> None:
    status = 401 if not messages else None
    mapper, _ = run_mapper(init(), *messages, result(is_error=True, api_error_status=status))
    outcome = mapper.outcome()
    assert outcome.error is not None and outcome.error.code is code


def test_overloaded_status_code() -> None:
    mapper, _ = run_mapper(init(), result(is_error=True, api_error_status=529))
    assert mapper.outcome().error.code is ErrorCode.UPSTREAM_UNAVAILABLE  # type: ignore[union-attr]


def test_max_turns_and_refusal() -> None:
    mapper, _ = run_mapper(init(), result(is_error=True, subtype="error_max_turns"))
    assert mapper.outcome().error.code is ErrorCode.MAX_TURNS  # type: ignore[union-attr]
    mapper, _ = run_mapper(init(), assistant("I can't help"), result(stop_reason="refusal"))
    outcome = mapper.outcome()
    assert outcome.status == "failed"
    assert outcome.error.code is ErrorCode.REFUSED  # type: ignore[union-attr]
    assert outcome.text == "I can't help"


def test_session_not_found_from_the_cli() -> None:
    mapper, _ = run_mapper()
    error = ProcessError(
        "Command failed", exit_code=1, stderr="No conversation found with session ID: x"
    )
    assert mapper.outcome(exception=error).error.code is ErrorCode.SESSION_NOT_FOUND  # type: ignore[union-attr]
    mapper, _ = run_mapper()
    outcome = mapper.outcome(stderr_tail="No conversation found with session ID: x")
    assert outcome.error.code is ErrorCode.SESSION_NOT_FOUND  # type: ignore[union-attr]
    mapper, _ = run_mapper(init(), result(is_error=True, subtype="error_during_execution"))
    assert mapper.outcome().error.code is ErrorCode.INTERNAL  # type: ignore[union-attr]


def test_cancel_and_timeout_precedence() -> None:
    mapper, _ = run_mapper(
        init(),
        block_start("text"),
        text_delta("partial"),
        result(
            is_error=True, subtype="error_during_execution", terminal_reason="aborted_streaming"
        ),
    )
    cancelled = mapper.outcome(cancelled=True)
    assert (cancelled.status, cancelled.text) == ("cancelled", "partial")
    timed_out = mapper.outcome(timed_out=True)
    assert timed_out.error.code is ErrorCode.TIMEOUT  # type: ignore[union-attr]
    finished, _ = run_mapper(init(), assistant("done"), result())
    assert finished.outcome(timed_out=True).status == "completed"


def test_api_retry_shows_retrying() -> None:
    _, sink = run_mapper(
        init(),
        SystemMessage(subtype="api_retry", data={"attempt": 2, "max_retries": 10}),
    )
    assert sink.kinds("status") == [("retrying", "attempt 2 of 10")]


def test_subagent_text_is_ignored() -> None:
    _, sink = run_mapper(
        init(),
        StreamEvent(
            uuid="u",
            session_id=SESSION,
            event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}},
            parent_tool_use_id="tool-1",
        ),
    )
    assert sink.texts() == ""


# ----- options and the deny hook -----


def request(**overrides: Any) -> RunRequest:
    values: dict[str, Any] = {
        "prompt": "hi",
        "user_text": "hi",
        "system_prompt": "You are SIFT.",
        "resume_session_id": None,
        "model": "claude-opus-5-5",
        "effort": "medium",
        "max_agent_steps": 8,
        "timeout_s": 30,
    }
    values.update(overrides)
    return RunRequest(**values)


def test_options_lock_the_agent_down(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, runner="claude")
    options = ClaudeRunner(settings).build_options(request(resume_session_id=SESSION), print)
    assert options.tools == []
    assert options.allowed_tools == []
    assert options.mcp_servers == {}
    assert options.strict_mcp_config is True
    assert options.permission_mode == "dontAsk"
    assert options.setting_sources == []
    assert options.cwd == str(settings.workspace_dir)
    assert options.resume == SESSION
    assert options.include_partial_messages is True
    assert options.max_turns == 8
    assert options.env["CLAUDE_CONFIG_DIR"] == str(settings.claude_config_dir)
    assert options.hooks is not None and len(options.hooks["PreToolUse"]) == 1
    assert '"cleanupPeriodDays"' in (options.settings or "")


@pytest.mark.anyio
async def test_deny_hook() -> None:
    hook = deny_unlisted_tools([])
    denied = await hook({"tool_name": "Bash"}, "t1", None)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    allow_sift = deny_unlisted_tools(["mcp__sift__*"])
    assert await allow_sift({"tool_name": "mcp__sift__search_email"}, "t2", None) == {}
    other = await allow_sift({"tool_name": "mcp__other__x"}, "t3", None)
    assert other["hookSpecificOutput"]["permissionDecision"] == "deny"


# ----- the run loop with a scripted client -----


class ScriptedClient:
    """Stands in for ClaudeSDKClient: yields messages, stops when interrupted."""

    def __init__(self, messages: list[Any], *, pause: float = 0.0, **_: Any) -> None:
        self._messages = messages
        self._pause = pause
        self._interrupted = asyncio.Event()
        self.queries: list[str] = []
        self.interrupts = 0

    async def __aenter__(self) -> ScriptedClient:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    async def interrupt(self) -> None:
        self.interrupts += 1
        self._interrupted.set()

    async def receive_response(self):
        for message in self._messages:
            if self._interrupted.is_set():
                break
            yield message
            if self._pause:
                try:
                    await asyncio.wait_for(self._interrupted.wait(), self._pause)
                except TimeoutError:
                    pass
        if self._interrupted.is_set():
            yield result(
                is_error=True, subtype="error_during_execution", terminal_reason="aborted_streaming"
            )


@pytest.mark.anyio
async def test_run_loop_completes(tmp_path: Path) -> None:
    clients: list[ScriptedClient] = []

    def factory(**kwargs: Any) -> ScriptedClient:
        client = ScriptedClient(
            [init(), block_start("text"), text_delta("pong"), assistant("pong"), result()]
        )
        clients.append(client)
        return client

    runner = ClaudeRunner(make_settings(tmp_path, runner="claude"), client_factory=factory)
    sink = RecordingSink()
    outcome = await runner.run(request(), sink, asyncio.Event())
    assert outcome.status == "completed"
    assert outcome.text == "pong"
    assert clients[0].queries == ["hi"]


@pytest.mark.anyio
async def test_run_loop_interrupts_on_cancel(tmp_path: Path) -> None:
    clients: list[ScriptedClient] = []
    words = [text_delta(f"{n} ") for n in range(100)]

    def factory(**kwargs: Any) -> ScriptedClient:
        client = ScriptedClient([init(), block_start("text"), *words, result()], pause=0.02)
        clients.append(client)
        return client

    runner = ClaudeRunner(make_settings(tmp_path, runner="claude"), client_factory=factory)
    cancel = asyncio.Event()

    class CancelAfterThree(RecordingSink):
        def on_text(self, delta: str) -> None:
            super().on_text(delta)
            if len(self.kinds("text")) == 3:
                cancel.set()

    outcome = await runner.run(request(), CancelAfterThree(), cancel)
    assert outcome.status == "cancelled"
    assert outcome.text.startswith("0 1 2")
    assert clients[0].interrupts == 1


@pytest.mark.anyio
async def test_run_loop_soft_timeout_interrupts(tmp_path: Path) -> None:
    words = [text_delta(f"{n} ") for n in range(1000)]

    def factory(**kwargs: Any) -> ScriptedClient:
        return ScriptedClient([init(), block_start("text"), *words, result()], pause=0.02)

    runner = ClaudeRunner(make_settings(tmp_path, runner="claude"), client_factory=factory)
    outcome = await runner.run(request(timeout_s=0.2), RecordingSink(), asyncio.Event())
    assert outcome.status == "failed"
    assert outcome.error is not None and outcome.error.code is ErrorCode.TIMEOUT
    assert outcome.text.startswith("0 ")


@pytest.mark.anyio
async def test_run_loop_survives_sdk_errors(tmp_path: Path) -> None:
    class Broken(ScriptedClient):
        async def query(self, prompt: str) -> None:
            raise ProcessError("Command failed", exit_code=1, stderr="boom")

    runner = ClaudeRunner(
        make_settings(tmp_path, runner="claude"), client_factory=lambda **kw: Broken([])
    )
    outcome = await runner.run(request(), RecordingSink(), asyncio.Event())
    assert outcome.status == "failed"
    assert outcome.error is not None and outcome.error.code is ErrorCode.INTERNAL


def test_transcript_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, runner="claude")
    runner = ClaudeRunner(settings)
    project = settings.claude_config_dir / "projects" / "sift"
    project.mkdir(parents=True)
    (project / f"{SESSION}.jsonl").write_text("{}\n")
    (project / SESSION).mkdir()
    (project / SESSION / "tool-results.txt").write_text("x")
    assert runner.session_exists(SESSION)
    assert not runner.session_exists("../../etc/passwd")
    assert not runner.session_exists("other-session-id")
    runner.delete_session_files(SESSION)
    assert not runner.session_exists(SESSION)
    assert not (project / SESSION).exists()


def test_thinking_block_type_is_importable() -> None:
    # Guards against SDK renames that would silently break status mapping.
    assert ThinkingBlock(thinking="", signature="").thinking == ""
