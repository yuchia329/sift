"""A scripted runner for tests and for app development without using Claude quota.

Commands (first word of the message):
  (anything else)   echo the message back, streamed word by word
  !slow N           stream numbered words for about N seconds
  !think N          show the "thinking" status for N seconds, then echo
  !long             a long multi-paragraph reply
  !ratelimit        report a rate-limit warning, then echo
  !error CODE       fail with that error code (rate_limited, auth_failed, ...)
  !crash            raise an exception mid-stream (exercises the server's safety net)
  !recall           say what this conversation's previous message was
  !mail QUERY       run the real search_email tool on the mail index and show its output
                    (shows the "Searching email…" status; needs a synced or seeded index)
  !read QUERY       search the mail index, then open the best match with get_email (the app
                    lists the emails it looked at under the reply)
  !chats QUERY      run the real search_chats tool on the chat index (`make dev-chats`)
  !show QUERY       search files with search_media, then show the first few with show_media
                    (the app shows them as a grid under the reply; `make dev-chats` loads a
                    choir chat with photos of sheet music: try `!show carolers`)
  !event TITLE      propose a calendar event "TITLE" for tomorrow 10:00-11:00 local time
                    (the app shows it as a card with Add to Calendar)
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from ..actions import zone as _zone
from .base import (
    ErrorCode,
    RateLimitSnapshot,
    RunDiagnostics,
    RunError,
    RunOutcome,
    RunRequest,
    RunSink,
    RunStatus,
    Usage,
)

FAKE_MODEL = "fake-model"
_HISTORY_LINE = re.compile(r"^\[[^\]]*\] User: (.*)$", re.MULTILINE)

_NO_INDEX = {
    "search_email": "No mail index yet: run `make dev-mail` to load sample emails.",
    "search_chats": "No chat index yet: run `make dev-chats` to load sample chats.",
}
_LONG_PARAGRAPH = (
    "This is a long reply from the fake runner. It exists so you can test scrolling,"
    " streaming and reattaching without spending any Claude usage. **Bold text** and"
    " `inline code` show that Markdown rendering works."
)


class FakeRunnerCrash(RuntimeError):
    pass


class FakeRunner:
    name = "fake"

    def __init__(self, *, words_per_second: float = 30.0) -> None:
        self._delay = 1.0 / words_per_second
        # session id -> user messages seen in that session (stands in for transcripts)
        self.sessions: dict[str, list[str]] = {}
        self.requests: list[RunRequest] = []

    async def self_check(self) -> str | None:
        return None

    def session_exists(self, session_id: str) -> bool:
        return session_id in self.sessions

    def delete_session_files(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        self.requests.append(req)
        started = time.monotonic()
        if req.resume_session_id is not None and req.resume_session_id not in self.sessions:
            return RunOutcome(
                status="failed",
                text="",
                error=RunError.of(
                    ErrorCode.SESSION_NOT_FOUND,
                    f"No conversation found with session ID: {req.resume_session_id}",
                ),
            )
        session_id = req.resume_session_id or str(uuid.uuid4())
        history = self.sessions.setdefault(session_id, [])
        sink.on_session(session_id)
        tools = req.toolkit.allowed_tools if req.toolkit else ()
        diagnostics = RunDiagnostics(tools=tuple(tools), api_key_source="none", model=FAKE_MODEL)

        parts: list[str] = []

        def outcome(
            status: RunStatus, error: RunError | None = None, stop_reason: str | None = None
        ) -> RunOutcome:
            text = "".join(parts)
            return RunOutcome(
                status=status,
                text=text,
                session_id=session_id,
                error=error,
                stop_reason=stop_reason,
                usage=Usage(input_tokens=len(req.prompt) // 4, output_tokens=len(text) // 4),
                cost_usd=0.0,
                duration_ms=int((time.monotonic() - started) * 1000),
                num_turns=1,
                diagnostics=diagnostics,
            )

        async def pause(seconds: float) -> bool:
            """Sleep unless cancelled. Returns True if cancelled."""
            try:
                await asyncio.wait_for(cancel.wait(), timeout=seconds)
            except TimeoutError:
                return False
            return True

        async def stream(words: list[str], delay: float) -> bool:
            sink.on_status("writing")
            for index, word in enumerate(words):
                if cancel.is_set() or await pause(delay):
                    return True
                piece = word if index == 0 else " " + word
                parts.append(piece)
                sink.on_text(piece)
            return False

        command, _, arg = req.user_text.strip().partition(" ")
        arg = arg.strip()
        try:
            async with asyncio.timeout(req.timeout_s):
                cancelled = False
                if command == "!error":
                    code = _error_code(arg)
                    resets_at = None
                    if code is ErrorCode.RATE_LIMITED:
                        resets_at = datetime.now(UTC) + timedelta(hours=1)
                        sink.on_rate_limit(_snapshot("rejected", resets_at, 1.0))
                    if await pause(self._delay * 5):
                        return outcome("cancelled")
                    return outcome("failed", error=RunError.of(code, resets_at=resets_at))
                if command == "!crash":
                    await stream("This reply will crash halfway".split(), self._delay)
                    raise FakeRunnerCrash("fake runner crashed on purpose")
                if command == "!slow":
                    seconds = _number(arg, default=10.0)
                    count = max(1, int(seconds / 0.25))
                    cancelled = await stream([str(n) for n in range(1, count + 1)], 0.25)
                elif command == "!think":
                    sink.on_status("thinking")
                    if await pause(_number(arg, default=3.0)):
                        return outcome("cancelled")
                    cancelled = await stream(f"Thought about it. {arg}".split(), self._delay)
                elif command == "!long":
                    words = "\n\n".join([_LONG_PARAGRAPH] * 12).split(" ")
                    cancelled = await stream(words, self._delay)
                elif command == "!ratelimit":
                    resets_at = datetime.now(UTC) + timedelta(hours=2)
                    sink.on_rate_limit(_snapshot("allowed_warning", resets_at, 0.91))
                    cancelled = await stream(
                        "Heads up: usage is getting high.".split(), self._delay
                    )
                elif command == "!recall":
                    cancelled = await stream(_recall(history, req.prompt).split(), self._delay)
                elif command == "!mail":
                    cancelled = await self._mail(req, sink, arg, pause, stream, parts)
                elif command == "!chats":
                    cancelled = await self._mail(
                        req, sink, arg, pause, stream, parts, tool="search_chats"
                    )
                elif command == "!read":
                    cancelled = await self._read(req, sink, arg, pause, parts)
                elif command == "!show":
                    cancelled = await self._show(req, sink, arg, pause, parts)
                elif command == "!event":
                    cancelled = await self._event(req, sink, arg, stream)
                else:
                    cancelled = await stream(f"You said: {req.user_text}".split(), self._delay)
        except TimeoutError:
            return outcome("failed", error=RunError.of(ErrorCode.TIMEOUT))
        finally:
            history.append(req.user_text)
        if cancelled:
            return outcome("cancelled")
        return outcome("completed", stop_reason="end_turn")

    async def _event(self, req: RunRequest, sink: RunSink, title: str, stream: Any) -> bool:
        tool = "mcp__sift__propose_event"
        if req.toolkit is None or tool not in req.toolkit.allowed_tools:
            return bool(await stream("Calendar proposals are switched off.".split(), self._delay))
        tomorrow = datetime.now(_zone(req.client_tz)) + timedelta(days=1)
        args = {
            "title": title or "Coffee with Sam",
            "start": f"{tomorrow:%Y-%m-%d}T10:00",
            "end": f"{tomorrow:%Y-%m-%d}T11:00",
            "location": "Blue Bottle, Mint Plaza",
            "notes": "Proposed by the fake runner.",
        }
        sink.on_status("tool", req.toolkit.describe(tool, args))
        output = await req.toolkit.call(tool, args, req.client_tz)
        sink.on_status("writing")
        return bool(await stream(f"{output} Tap Add to Calendar to keep it.".split(), self._delay))

    async def _mail(
        self,
        req: RunRequest,
        sink: RunSink,
        query: str,
        pause: Any,
        stream: Any,
        parts: list[str],
        *,
        tool: str = "search_email",
    ) -> bool:
        """Run a search tool (search_email or search_chats) and show its raw output."""
        full = f"mcp__sift__{tool}"
        if req.toolkit is None or full not in req.toolkit.allowed_tools:
            missing = _NO_INDEX.get(tool, _NO_INDEX["search_email"])
            return bool(await stream(missing.split(" "), self._delay))
        args = {"query": query, "limit": 5}
        sink.on_status("tool", req.toolkit.describe(full, None))
        if await pause(0.4):
            return True
        sink.on_status("tool", req.toolkit.describe(full, args))
        output = await req.toolkit.call(tool, args, req.client_tz)
        if await pause(0.6):
            return True
        reply = f"The search tool returned:\n\n```\n{output[:4000]}\n```"
        sink.on_status("writing")
        for chunk in _chunks(reply, 40):
            if await pause(self._delay):
                return True
            parts.append(chunk)
            sink.on_text(chunk)
        return False

    async def _read(
        self, req: RunRequest, sink: RunSink, query: str, pause: Any, parts: list[str]
    ) -> bool:
        search, read = "mcp__sift__search_email", "mcp__sift__get_email"
        if req.toolkit is None or read not in req.toolkit.allowed_tools:
            reply = "No mail index yet: run `make dev-mail` to load sample emails."
        else:
            args = {"query": query, "limit": 5}
            sink.on_status("tool", req.toolkit.describe(search, args))
            found = await req.toolkit.call(search, args, req.client_tz)
            best = re.search(r'<email id="(e\d+)"', found)
            if best is None:
                reply = f"No email matches “{query}”."
            else:
                if await pause(0.4):
                    return True
                sink.on_status("tool", req.toolkit.describe(read, {"id": best.group(1)}))
                email = await req.toolkit.call(read, {"id": best.group(1)}, req.client_tz)
                subject = re.search(r"^Subject: (.*)$", email, re.MULTILINE)
                reply = (
                    f"The best match is “{subject.group(1) if subject else best.group(1)}”."
                    " The emails I looked at are listed under this reply."
                )
        if await pause(0.4):
            return True
        sink.on_status("writing")
        for chunk in _chunks(reply, 40):
            if await pause(self._delay):
                return True
            parts.append(chunk)
            sink.on_text(chunk)
        return False

    async def _show(
        self, req: RunRequest, sink: RunSink, query: str, pause: Any, parts: list[str]
    ) -> bool:
        search, show = "mcp__sift__search_media", "mcp__sift__show_media"
        if req.toolkit is None or show not in req.toolkit.allowed_tools:
            reply = "No files are indexed yet: run `make dev-chats` to load sample photos."
        else:
            args: dict[str, Any] = {"limit": SHOW_LIMIT}
            if query:
                args["query"] = query
            sink.on_status("tool", req.toolkit.describe(search, args))
            found = await req.toolkit.call(search, args, req.client_tz)
            ids = re.findall(r'<(?:file|photo) id="(m\d+)"', found)[:SHOW_LIMIT]
            if not ids:
                reply = f"No file matches “{query}”."
            else:
                if await pause(0.4):
                    return True
                sink.on_status("tool", req.toolkit.describe(show, {"ids": ids}))
                await req.toolkit.call(show, {"ids": ids}, req.client_tz)
                reply = (
                    f"Here {'are' if len(ids) != 1 else 'is'} {len(ids)}"
                    f" file{'s' if len(ids) != 1 else ''} matching “{query or 'anything'}”."
                )
        if await pause(0.4):
            return True
        sink.on_status("writing")
        for chunk in _chunks(reply, 40):
            if await pause(self._delay):
                return True
            parts.append(chunk)
            sink.on_text(chunk)
        return False


SHOW_LIMIT = 6


def _chunks(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _recall(history: list[str], prompt: str) -> str:
    if history:
        return f"From the session, your previous message was: {history[-1]}"
    restored = _HISTORY_LINE.findall(prompt)
    if restored:
        return f"From the restored history, your previous message was: {restored[-1]}"
    return "I don't remember anything before this message."


def _error_code(value: str) -> ErrorCode:
    try:
        return ErrorCode(value)
    except ValueError:
        return ErrorCode.INTERNAL


def _number(value: str, default: float) -> float:
    try:
        return max(0.0, float(value))
    except ValueError:
        return default


def _snapshot(status: str, resets_at: datetime, utilization: float) -> RateLimitSnapshot:
    return RateLimitSnapshot(
        status=status,
        resets_at=resets_at,
        rate_limit_type="five_hour",
        utilization=utilization,
        observed_at=datetime.now(UTC),
    )
