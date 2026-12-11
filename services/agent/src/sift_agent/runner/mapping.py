"""Translate Agent SDK messages into sink callbacks and a final RunOutcome.

Pure logic with no I/O, so it is unit-tested with the SDK's own message dataclasses.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
)
from claude_agent_sdk.types import StreamEvent

from .base import (
    ErrorCode,
    RateLimitSnapshot,
    RunDiagnostics,
    RunError,
    RunOutcome,
    RunSink,
    Usage,
)

SESSION_NOT_FOUND_PATTERN = re.compile(r"No conversation found", re.IGNORECASE)
BLOCK_SEPARATOR = "\n\n"
_THINKING_BLOCKS = frozenset({"thinking", "redacted_thinking"})
_TOOL_BLOCKS = frozenset({"tool_use", "server_tool_use", "mcp_tool_use"})


DescribeTool = Callable[[str, dict[str, Any] | None], str]


def _plain_tool_name(name: str, _args: dict[str, Any] | None) -> str:
    return name.rsplit("__", 1)[-1] or "tool"


class TurnMapper:
    def __init__(
        self,
        sink: RunSink,
        *,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
        describe_tool: DescribeTool | None = None,
    ) -> None:
        self._sink = sink
        self._utc_now = utc_now
        self._describe = describe_tool or _plain_tool_name
        self._tool_inputs: dict[int, tuple[str, list[str]]] = {}  # block index -> name, json
        self.session_id: str | None = None
        self.diagnostics: RunDiagnostics | None = None
        self.result: ResultMessage | None = None
        self._streamed: list[str] = []
        self._blocks: list[str] = []  # final text of each top-level text block, in order
        self._assistant_error: str | None = None
        self._assistant_stop_reason: str | None = None
        self._rejected: RateLimitSnapshot | None = None

    # ----- feeding -----

    @property
    def streamed_text(self) -> str:
        return "".join(self._streamed)

    @property
    def final_text(self) -> str:
        if self._blocks:
            return BLOCK_SEPARATOR.join(self._blocks)
        if self.result is not None and not self.result.is_error and self.result.result:
            return self.result.result
        return ""

    def feed(self, message: Any) -> None:
        if isinstance(message, StreamEvent):
            if message.parent_tool_use_id is None:
                self._on_stream_event(message.event)
        elif isinstance(message, AssistantMessage):
            if message.parent_tool_use_id is None:
                self._on_assistant(message)
        elif isinstance(message, RateLimitEvent):
            self._on_rate_limit(message)
        elif isinstance(message, ResultMessage):
            self.result = message
            self._set_session(message.session_id)
        elif isinstance(message, SystemMessage):
            if message.subtype == "init":
                self._on_init(message.data)
            elif message.subtype == "api_retry":
                data = message.data
                attempt, limit = data.get("attempt"), data.get("max_retries")
                detail = f"attempt {attempt} of {limit}" if attempt and limit else None
                self._sink.on_status("retrying", detail)

    def _set_session(self, session_id: str | None) -> None:
        if session_id and session_id != self.session_id:
            self.session_id = session_id
            self._sink.on_session(session_id)

    def _on_init(self, data: dict[str, Any]) -> None:
        self._set_session(data.get("session_id"))
        tools = data.get("tools")
        self.diagnostics = RunDiagnostics(
            tools=tuple(str(t) for t in tools) if isinstance(tools, list) else None,
            api_key_source=data.get("apiKeySource"),
            model=data.get("model"),
            cli_version=data.get("claude_code_version"),
        )

    def _on_stream_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            block_type = block.get("type")
            if block_type in _THINKING_BLOCKS:
                self._sink.on_status("thinking")
            elif block_type == "text":
                self._sink.on_status("writing")
                if self._streamed:
                    self._emit(BLOCK_SEPARATOR)  # same separator final_text uses
                text = block.get("text")
                if text:
                    self._emit(text)
            elif block_type in _TOOL_BLOCKS:
                name = str(block.get("name") or "")
                self._tool_inputs[int(event.get("index") or 0)] = (name, [])
                self._sink.on_status("tool", self._describe(name, None))
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self._emit(delta["text"])
            elif delta.get("type") == "input_json_delta":
                pending = self._tool_inputs.get(int(event.get("index") or 0))
                if pending is not None:
                    pending[1].append(str(delta.get("partial_json") or ""))
        elif kind == "content_block_stop":
            pending = self._tool_inputs.pop(int(event.get("index") or 0), None)
            if pending is not None:
                name, parts = pending
                try:
                    args = json.loads("".join(parts) or "{}")
                except ValueError:
                    args = None
                self._sink.on_status(
                    "tool", self._describe(name, args if isinstance(args, dict) else None)
                )

    def _on_assistant(self, message: AssistantMessage) -> None:
        if message.error is not None or message.model == "<synthetic>":
            # The CLI reports API failures as a synthetic assistant message whose text is
            # an error notice, not a reply. Classify it; never show it as the answer.
            self._assistant_error = message.error or "unknown"
            return
        if message.stop_reason:
            self._assistant_stop_reason = message.stop_reason
        texts = [block.text for block in message.content if isinstance(block, TextBlock)]
        if not texts:
            return
        self._blocks.extend(texts)
        # Without partial streaming (or if some deltas were missed), send what is missing
        # so the client's text converges on the final text before `done` arrives.
        final, streamed = self.final_text, self.streamed_text
        if len(final) > len(streamed) and final.startswith(streamed):
            self._emit(final[len(streamed) :])

    def _on_rate_limit(self, event: RateLimitEvent) -> None:
        info = event.rate_limit_info
        snapshot = RateLimitSnapshot(
            status=info.status,
            resets_at=datetime.fromtimestamp(info.resets_at, UTC) if info.resets_at else None,
            rate_limit_type=info.rate_limit_type,
            utilization=info.utilization,
            observed_at=self._utc_now(),
        )
        if info.status == "rejected":
            self._rejected = snapshot
        self._sink.on_rate_limit(snapshot)

    def _emit(self, text: str) -> None:
        self._streamed.append(text)
        self._sink.on_text(text)

    # ----- the outcome -----

    def outcome(
        self,
        *,
        cancelled: bool = False,
        timed_out: bool = False,
        exception: BaseException | None = None,
        stderr_tail: str = "",
    ) -> RunOutcome:
        final, streamed = self.final_text, self.streamed_text
        text = final if final and (final.startswith(streamed) or not streamed) else streamed
        result = self.result

        def build(status: str, error: RunError | None = None) -> RunOutcome:
            return RunOutcome(
                status=status,  # type: ignore[arg-type]
                text=text,
                session_id=self.session_id,
                error=error,
                stop_reason=(result.stop_reason if result else None) or self._assistant_stop_reason,
                usage=_usage(result.usage) if result else None,
                cost_usd=result.total_cost_usd if result else None,
                duration_ms=result.duration_ms if result else None,
                num_turns=result.num_turns if result else None,
                diagnostics=self.diagnostics,
            )

        if cancelled:
            return build("cancelled")
        succeeded = (
            result is not None
            and not result.is_error
            and result.subtype == "success"
            and self._assistant_error is None
        )
        if succeeded and self._stop_reason() != "refusal":
            return build("completed")  # also when it finished just as the timeout hit
        if timed_out:
            return build("failed", RunError.of(ErrorCode.TIMEOUT))
        return build("failed", self._classify(exception, stderr_tail))

    def _stop_reason(self) -> str | None:
        if self.result is not None and self.result.stop_reason:
            return self.result.stop_reason
        return self._assistant_stop_reason

    def _classify(self, exception: BaseException | None, stderr_tail: str) -> RunError:
        result = self.result
        status = result.api_error_status if result else None
        kind = self._assistant_error
        if self._stop_reason() == "refusal":
            return RunError.of(ErrorCode.REFUSED)
        if kind == "authentication_failed" or status in (401, 403):
            return RunError.of(ErrorCode.AUTH_FAILED)
        if kind == "billing_error" or status == 402:
            return RunError.of(ErrorCode.BILLING)
        if kind == "rate_limit" or status == 429 or self._rejected is not None:
            resets_at = self._rejected.resets_at if self._rejected else None
            return RunError.of(ErrorCode.RATE_LIMITED, resets_at=resets_at)
        if kind == "server_error" or (status is not None and (status >= 500 or status == 529)):
            return RunError.of(ErrorCode.UPSTREAM_UNAVAILABLE)
        if kind == "invalid_request" or status in (400, 413):
            return RunError.of(ErrorCode.INVALID_REQUEST)
        if result is not None and (
            result.subtype == "error_max_turns" or result.terminal_reason == "max_turns"
        ):
            return RunError.of(ErrorCode.MAX_TURNS)
        evidence = " ".join(
            [
                *(result.errors or [] if result else []),
                str(exception) if exception else "",
                stderr_tail,
            ]
        )
        if SESSION_NOT_FOUND_PATTERN.search(evidence) and not self._streamed:
            return RunError.of(ErrorCode.SESSION_NOT_FOUND)
        return RunError.of(ErrorCode.INTERNAL)


def _usage(raw: dict[str, Any] | None) -> Usage | None:
    if not raw:
        return None

    def number(key: str) -> int:
        value = raw.get(key)
        return value if isinstance(value, int) else 0

    return Usage(
        input_tokens=number("input_tokens"),
        output_tokens=number("output_tokens"),
        cache_read_input_tokens=number("cache_read_input_tokens"),
        cache_creation_input_tokens=number("cache_creation_input_tokens"),
    )
