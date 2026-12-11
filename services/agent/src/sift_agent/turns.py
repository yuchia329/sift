"""Server-owned turns: each turn runs as an asyncio task and writes to an in-memory event log.

Invariants (each has a test in tests/test_turn_manager.py):
1. Event seq starts at 1 (`meta`), has no gaps, and ends with exactly one terminal event.
2. The turn task never touches an HTTP connection. Subscribers only read the log, so a
   client can disconnect or reconnect at any time without affecting the turn.
3. Finishing order: persist the result, release the conversation, emit the terminal
   event. A client that sees `done` can send its next message immediately.
4. At most one running turn per conversation, max_concurrent_turns overall, and
   max_turns_per_hour started per rolling hour.
5. Turn state lives in this process, so the server runs exactly one worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import resource
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar

from .actions import ActionTools
from .chats.tools import ChatTools
from .config import Settings
from .mail.tools import MailTools, SourceKey
from .media.tools import MediaTools
from .prompting import (
    ClientContext,
    build_history_preamble,
    build_user_prompt,
    make_title,
    system_prompt,
)
from .runner.base import (
    AgentRunner,
    ErrorCode,
    Phase,
    RateLimitSnapshot,
    RunDiagnostics,
    RunError,
    RunOutcome,
    RunRequest,
)
from .schemas import dt_to_iso
from .scope import EVERYWHERE, Place, Scope, list_places, place_name
from .store import MessageStatus, Store, TurnRecords
from .toolkit import TurnToolkit

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

TERMINAL_EVENTS = frozenset({"done", "error"})
HOUR_S = 3600.0
JANITOR_INTERVAL_S = 30.0
MAX_SOURCES = 20  # per reply: emails opened, and emails only seen in search results
MAX_MEDIA = 20  # files shown under one reply (show_media)


class TurnRejected(Exception):
    code = "rejected"
    status_code = 400

    def __init__(
        self,
        message: str,
        *,
        retry_after: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after
        self.details = details


class ConversationBusy(TurnRejected):
    code = "conversation_busy"
    status_code = 409

    def __init__(self, active_turn_id: str) -> None:
        super().__init__(
            "A reply is already running in this conversation.",
            details={"active_turn_id": active_turn_id},
        )


class ServerBusy(TurnRejected):
    code = "server_busy"
    status_code = 429


class HourlyLimit(TurnRejected):
    code = "hourly_limit"
    status_code = 429


class ShuttingDown(TurnRejected):
    code = "shutting_down"
    status_code = 503


@dataclass(frozen=True, slots=True)
class TurnEvent:
    seq: int
    type: str
    data: dict[str, Any]


class Turn:
    def __init__(self, records: TurnRecords, *, model: str, scope: Scope = EVERYWHERE) -> None:
        self.id = records.turn_id
        self.conversation_id = records.conversation_id
        self.user_message_id = records.user_message_id
        self.assistant_message_id = records.assistant_message_id
        self.model = model
        self.events: list[TurnEvent] = []
        self._changed = asyncio.Event()
        self.cancel = asyncio.Event()
        self.cancel_reason: Literal["user", "shutdown"] | None = None
        self.text_parts: list[str] = []
        self.session_id: str | None = None
        self.last_status: tuple[str, str | None] | None = None
        self.proposals: list[dict[str, Any]] = []  # actions for the owner to confirm in the app
        self.sources: dict[str, dict[str, Any]] = {}  # emails the agent was shown, by id
        self.source_keys: dict[str, list[str]] = {}  # their [mailbox, provider id]; server only
        self.media: dict[str, dict[str, Any]] = {}  # files shown to the owner, by id, in order
        self.media_keys: dict[str, str] = {}  # their SHA-256; server only
        self.scope = scope  # the places the owner limited this message to
        self.places: dict[str, Place] = {}  # every place there was, for names
        self.searched: dict[str, dict[str, Any]] = {}  # places searched, by id, in order
        self.started_monotonic = time.monotonic()
        self.first_text_monotonic: float | None = None
        self.finished_monotonic: float | None = None
        self.finalizing = False
        self.task: asyncio.Task[None] | None = None

    @property
    def last_seq(self) -> int:
        return len(self.events)

    @property
    def finished(self) -> bool:
        return self.finished_monotonic is not None

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    def emit(self, type_: str, data: dict[str, Any]) -> TurnEvent:
        if self.finished:
            raise RuntimeError(f"turn {self.id} already ended; cannot emit {type_}")
        event = TurnEvent(seq=len(self.events) + 1, type=type_, data=data)
        self.events.append(event)
        if type_ in TERMINAL_EVENTS:
            self.finished_monotonic = time.monotonic()
        # Wake every waiting subscriber, and give later waiters a fresh event.
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()
        return event

    def request_cancel(self, reason: Literal["user", "shutdown"]) -> None:
        if self.cancel_reason is None:
            self.cancel_reason = reason
        self.cancel.set()

    async def subscribe(self, after: int = 0) -> AsyncIterator[TurnEvent]:
        """Yield events with seq > after, live, until the terminal event."""
        cursor = max(0, after)
        while True:
            changed = self._changed  # taken before reading, so no emit can slip past
            while cursor < len(self.events):
                event = self.events[cursor]
                cursor += 1
                yield event
                if event.type in TERMINAL_EVENTS:
                    return
            if self.finished:
                return
            await changed.wait()


class _TurnSink:
    """RunSink that turns runner callbacks into events on one turn."""

    def __init__(self, manager: TurnManager, turn: Turn) -> None:
        self._manager = manager
        self._turn = turn

    def on_session(self, session_id: str) -> None:
        self._turn.session_id = session_id

    def on_status(self, phase: Phase, detail: str | None = None) -> None:
        turn = self._turn
        if turn.finished or turn.last_status == (phase, detail):
            return
        turn.last_status = (phase, detail)
        turn.emit("status", {"phase": phase, "detail": detail})

    def on_text(self, delta: str) -> None:
        turn = self._turn
        if not delta or turn.finished:
            return
        if turn.first_text_monotonic is None:
            turn.first_text_monotonic = time.monotonic()
        turn.text_parts.append(delta)
        turn.emit("delta", {"text": delta})

    def on_rate_limit(self, snapshot: RateLimitSnapshot) -> None:
        self._manager.rate_limit = snapshot
        if not self._turn.finished:
            self._turn.emit("rate_limit", rate_limit_payload(snapshot))

    def on_proposal(self, proposal: dict[str, Any]) -> None:
        """An action tool's proposal: sent to the app now, saved with the reply at the end."""
        turn = self._turn
        if turn.finished or turn.finalizing:
            return
        turn.proposals.append(proposal)
        turn.emit("proposal", proposal)

    def on_source(self, source: dict[str, Any], key: SourceKey) -> None:
        """An email a mail tool showed the agent: listed under the reply in the app, so the
        owner can see where an answer came from. A search result opened later is sent again
        with `opened` set. At most MAX_SOURCES of each kind per reply. The key (mailbox and
        provider id) stays on the server: the sources endpoint finds the email by it."""
        turn = self._turn
        if turn.finished or turn.finalizing:
            return
        known = turn.sources.get(source["id"])
        if known is not None:
            if known["opened"] or not source["opened"]:
                return
            source = {**known, "opened": True}
        if sum(s["opened"] == source["opened"] for s in turn.sources.values()) >= MAX_SOURCES:
            return  # an opened one past the cap stays listed as found
        turn.sources[source["id"]] = source
        turn.source_keys[source["id"]] = list(key)
        turn.emit("source", source)

    def on_searched(self, place_ids: Sequence[str]) -> None:
        """A search or count covered these places (mail:gmail, chat:line): the app lists
        them under the reply ("Searched Gmail, LINE") and offers to search again elsewhere.
        Each event carries the whole list so far, with how many searches each place had."""
        turn = self._turn
        if turn.finished or turn.finalizing or not place_ids:
            return
        for place_id in place_ids:
            entry = turn.searched.get(place_id)
            if entry is None:
                place = turn.places.get(place_id)
                entry = {
                    "id": place_id,
                    "kind": place.kind if place else place_id.partition(":")[0],
                    "name": place_name(place_id, turn.places),
                    "searches": 0,
                }
                turn.searched[place_id] = entry
            entry["searches"] += 1
        turn.emit("searched", {"places": [dict(entry) for entry in turn.searched.values()]})

    def on_media(self, item: dict[str, Any], sha256: str) -> None:
        """A file the agent showed the owner (show_media): listed under the reply in the app,
        once per file, at most MAX_MEDIA. The hash stays on the server: the media endpoint
        finds the file by it, because file ids change when a chat is collected again."""
        turn = self._turn
        if turn.finished or turn.finalizing:
            return
        if item["id"] in turn.media or len(turn.media) >= MAX_MEDIA:
            return
        turn.media[item["id"]] = item
        turn.media_keys[item["id"]] = sha256
        turn.emit("media", item)


def rate_limit_payload(snapshot: RateLimitSnapshot) -> dict[str, Any]:
    return {
        "status": snapshot.status,
        "resets_at": dt_to_iso(snapshot.resets_at) if snapshot.resets_at else None,
        "rate_limit_type": snapshot.rate_limit_type,
        "utilization": snapshot.utilization,
    }


class TurnManager:
    def __init__(
        self,
        *,
        store: Store,
        runner: AgentRunner,
        settings: Settings,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
        toolkit_source: Callable[[], MailTools | None] | None = None,
        chat_source: Callable[[], ChatTools | None] | None = None,
        media_source: Callable[[], MediaTools | None] | None = None,
    ) -> None:
        self._store = store
        self._runner = runner
        self._settings = settings
        self._utc_now = utc_now
        self._toolkit_source = toolkit_source  # the mail tools, once a mailbox is connected
        self._chat_source = chat_source  # the chat tools, once a chat is imported
        self._media_source = media_source  # the media tools, once a file is indexed
        self._turns: dict[str, Turn] = {}
        self._active: dict[str, Turn] = {}  # conversation id -> running turn
        self._tasks: set[asyncio.Task[None]] = set()  # strong refs so tasks are not GC'd
        self._start_lock = asyncio.Lock()
        self._started_at: deque[float] = deque()  # monotonic start times, last hour
        self._shutting_down = False
        self._janitor: asyncio.Task[None] | None = None
        self.rate_limit: RateLimitSnapshot | None = None
        self.last_diagnostics: tuple[datetime, RunDiagnostics] | None = None

    # ----- queries -----

    @property
    def active_count(self) -> int:
        return len(self._active)

    def live_media_keys(self, conversation_id: str, message_id: str) -> dict[str, str] | None:
        """The media keys of a reply that is still in memory (it may not be saved yet)."""
        for turn in self._turns.values():
            if turn.assistant_message_id == message_id and turn.conversation_id == conversation_id:
                return dict(turn.media_keys)
        return None

    def live_source_keys(
        self, conversation_id: str, message_id: str
    ) -> dict[str, list[str]] | None:
        """The source keys of a reply that is still in memory (it may not be saved yet)."""
        for turn in self._turns.values():
            if turn.assistant_message_id == message_id and turn.conversation_id == conversation_id:
                return dict(turn.source_keys)
        return None

    async def places(self, *, counts: bool = True) -> list[Place]:
        """Every place there is to search (`GET /v1/places`); without `counts`, cheaper."""
        mail = await self._tools_from(self._toolkit_source)
        chats = await self._tools_from(self._chat_source)
        media = await self._tools_from(self._media_source)
        return await asyncio.to_thread(list_places, mail, chats, counts=counts, media=media)

    def get_turn(self, turn_id: str) -> Turn | None:
        self._evict_expired()
        return self._turns.get(turn_id)

    def active_turn(self, conversation_id: str) -> Turn | None:
        return self._active.get(conversation_id)

    # ----- lifecycle -----

    def start(self) -> None:
        if self._janitor is None:
            self._janitor = asyncio.create_task(self._janitor_loop(), name="turn-janitor")

    async def shutdown(self, grace: float = 10.0) -> None:
        """Stop accepting turns, interrupt running ones, and wait for them to persist."""
        self._shutting_down = True
        if self._janitor is not None:
            self._janitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._janitor
            self._janitor = None
        running = list(self._active.values())
        for turn in running:
            turn.request_cancel("shutdown")
        tasks = [turn.task for turn in running if turn.task is not None]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=grace)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=5)

    # ----- commands -----

    async def start_turn(
        self,
        *,
        conversation_id: str,
        text: str,
        client_message_id: str,
        context: ClientContext,
        scope: Scope = EVERYWHERE,
        scope_places: Sequence[Place] = (),
    ) -> tuple[TurnRecords, bool]:
        """Returns (records, created). created is False for a repeated client_message_id.
        `scope`: the places the message may look in; `scope_places` are those places,
        saved with the user's message so the app can show them."""
        async with self._start_lock:
            existing = await self._store.find_turn_by_client_message_id(
                conversation_id, client_message_id
            )
            if existing is not None:
                return existing, False
            if self._shutting_down:
                raise ShuttingDown("The server is restarting. Try again in a moment.")
            active = self._active.get(conversation_id)
            if active is not None:
                raise ConversationBusy(active.id)
            if len(self._active) >= self._settings.max_concurrent_turns:
                raise ServerBusy("The server is busy with other replies.", retry_after=5)
            now = time.monotonic()
            while self._started_at and now - self._started_at[0] >= HOUR_S:
                self._started_at.popleft()
            if len(self._started_at) >= self._settings.max_turns_per_hour:
                retry_after = int(self._started_at[0] + HOUR_S - now) + 1
                raise HourlyLimit("Hourly message limit reached.", retry_after=retry_after)

            records = await self._store.begin_turn(
                conversation_id=conversation_id,
                turn_id=str(uuid.uuid4()),
                user_message_id=str(uuid.uuid4()),
                assistant_message_id=str(uuid.uuid4()),
                user_text=text,
                client_message_id=client_message_id,
                client_context=_context_json(context),
                title_if_new=make_title(text),
                now_ms=_ms(self._utc_now()),
                scope=[_place_ref(place) for place in scope_places] if scope.limited else None,
            )
            self._started_at.append(now)
            turn = Turn(records, model=self._settings.model, scope=scope)
            self._turns[turn.id] = turn
            self._active[conversation_id] = turn
            turn.emit(
                "meta",
                {
                    "turn_id": turn.id,
                    "conversation_id": turn.conversation_id,
                    "user_message_id": turn.user_message_id,
                    "assistant_message_id": turn.assistant_message_id,
                    "model": turn.model,
                    "started_at": dt_to_iso(self._utc_now()),
                },
            )
            turn.last_status = ("starting", None)
            turn.emit("status", {"phase": "starting", "detail": None})
            task = asyncio.create_task(self._drive(turn, text, context), name=f"turn-{turn.id}")
            turn.task = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return records, True

    def cancel_turn(self, turn_id: str) -> bool:
        turn = self.get_turn(turn_id)
        if turn is None:
            return False
        if not turn.finished:
            turn.request_cancel("user")
        return True

    async def delete_conversation(self, conversation_id: str) -> bool:
        """Delete rows and transcript files. Raises ConversationBusy while a turn runs."""
        async with self._start_lock:
            active = self._active.get(conversation_id)
            if active is not None:
                raise ConversationBusy(active.id)
            found, session_id = await self._store.delete_conversation(conversation_id)
        if session_id:
            try:
                self._runner.delete_session_files(session_id)
            except OSError:
                logger.exception("could not delete transcript files")
        for turn_id in [t.id for t in self._turns.values() if t.conversation_id == conversation_id]:
            self._turns.pop(turn_id, None)
        return found

    # ----- the turn task -----

    async def _drive(self, turn: Turn, text: str, context: ClientContext) -> None:
        sink = _TurnSink(self, turn)
        resumed = False
        preamble_used = False
        try:
            conversation = await self._store.get_conversation(turn.conversation_id)
            session_id = conversation.sdk_session_id if conversation else None
            resume = session_id if session_id and self._runner.session_exists(session_id) else None
            outcome, preamble_used = await self._run_once(turn, sink, text, context, resume)
            if (
                resume is not None
                and outcome.status == "failed"
                and outcome.error is not None
                and outcome.error.code is ErrorCode.SESSION_NOT_FOUND
                and not turn.text
                and not turn.cancel.is_set()
            ):
                logger.warning("transcript missing; retrying without resume")
                outcome, preamble_used = await self._run_once(turn, sink, text, context, None)
            else:
                resumed = resume is not None
        except asyncio.CancelledError:
            await self._finish(
                turn,
                RunOutcome(
                    status="failed", text=turn.text, error=RunError.of(ErrorCode.INTERRUPTED)
                ),
                resumed=resumed,
                preamble_used=preamble_used,
            )
            raise
        except Exception:
            logger.exception("turn crashed", extra={"fields": {"turn_id": turn.id}})
            outcome = RunOutcome(
                status="failed", text=turn.text, error=RunError.of(ErrorCode.INTERNAL)
            )
        await self._finish(turn, outcome, resumed=resumed, preamble_used=preamble_used)

    async def _run_once(
        self,
        turn: Turn,
        sink: _TurnSink,
        text: str,
        context: ClientContext,
        resume: str | None,
    ) -> tuple[RunOutcome, bool]:
        preamble = ""
        if resume is None:
            history = await self._store.list_messages(turn.conversation_id)
            preamble = build_history_preamble(
                [m for m in history if m.turn_id != turn.id], context.tz
            )
        toolkit = await self._toolkit(turn, sink)
        line = toolkit.context_line() if toolkit is not None else None
        request = RunRequest(
            prompt=build_user_prompt(
                text, context, self._utc_now(), preamble, [line] if line else ()
            ),
            user_text=text,
            system_prompt=system_prompt(
                self._settings.owner_name, toolkit.prompt_section() if toolkit else None
            ),
            resume_session_id=resume,
            model=self._settings.model,
            effort=self._settings.effort,
            max_agent_steps=self._settings.max_agent_steps,
            timeout_s=self._settings.turn_timeout_s,
            client_tz=context.tz,
            toolkit=toolkit,
        )
        outcome = await self._runner.run(request, sink, turn.cancel)
        return outcome, bool(preamble)

    async def _toolkit(self, turn: Turn, sink: _TurnSink) -> TurnToolkit | None:
        """The mail tools (if a mailbox is connected), the chat tools (if a chat is imported),
        the media tools (if a file is indexed) and, unless switched off, the action tools
        bound to this turn's events, all limited to the turn's scope."""
        mail = await self._tools_from(self._toolkit_source)
        chats = await self._tools_from(self._chat_source)
        media = await self._tools_from(self._media_source)
        actions = None
        if self._settings.actions != "off":
            actions = ActionTools(sink.on_proposal, now=self._utc_now)
        if mail is None and chats is None and media is None and actions is None:
            return None
        scope = turn.scope
        places: list[Place] = []
        chats_in_scope: frozenset[str] | None = None if scope.chat_apps is None else frozenset()
        try:  # in a thread: it reads the indexes

            def survey() -> tuple[list[Place], frozenset[str] | None]:
                found = list_places(mail, chats, counts=False, media=media)
                if scope.chat_apps is None or chats is None:
                    return found, chats_in_scope
                return found, frozenset(c.id for c in chats.overview() if scope.app_ok(c.app))

            places, chats_in_scope = await asyncio.to_thread(survey)
        except Exception:  # names fall back to ids; a limited scope keeps no chat files
            logger.warning("places unavailable", exc_info=True)
        turn.places = {place.id: place for place in places}
        return TurnToolkit(
            mail,
            actions,
            on_source=sink.on_source,
            chats=chats,
            media=media,
            on_media=sink.on_media,
            scope=scope,
            places=places,
            chats_in_scope=chats_in_scope,
            on_searched=sink.on_searched,
        )

    @staticmethod
    async def _tools_from(source: Callable[[], _T | None] | None) -> _T | None:
        if source is None:
            return None
        try:  # in a thread: it reads an index, which may be busy with another search
            return await asyncio.to_thread(source)
        except Exception:  # never fail a turn because the tools are unavailable
            logger.warning("toolkit unavailable", exc_info=True)
            return None

    async def _finish(
        self, turn: Turn, outcome: RunOutcome, *, resumed: bool, preamble_used: bool
    ) -> None:
        if turn.finalizing:
            return
        turn.finalizing = True
        if outcome.diagnostics is not None:
            self.last_diagnostics = (self._utc_now(), outcome.diagnostics)
        db_status, event_type, data, error = self._terminal(turn, outcome)
        text = data["text"] if event_type == "done" else data["partial_text"]
        meta = {
            "error": {"code": error.code.value, "message": error.message} if error else None,
            "stop_reason": outcome.stop_reason,
            "usage": asdict(outcome.usage) if outcome.usage else None,
            "cost_usd": outcome.cost_usd,
            "duration_ms": outcome.duration_ms,
            "num_turns": outcome.num_turns,
            "model": turn.model,
            "resumed": resumed,
            "preamble_used": preamble_used,
        }
        if turn.proposals:
            meta["proposals"] = turn.proposals
        if turn.sources:
            meta["sources"] = list(turn.sources.values())
            meta["source_keys"] = dict(turn.source_keys)
        if turn.media:
            meta["media"] = list(turn.media.values())
            meta["media_keys"] = dict(turn.media_keys)
        if turn.searched:
            meta["searched"] = list(turn.searched.values())
        try:
            await self._store.finish_assistant(
                message_id=turn.assistant_message_id,
                conversation_id=turn.conversation_id,
                text=text,
                status=db_status,
                meta=meta,
                session_id=outcome.session_id or turn.session_id,
                now_ms=_ms(self._utc_now()),
            )
        except Exception:
            # The startup sweep will mark the row interrupted.
            logger.exception(
                "could not persist turn result", extra={"fields": {"turn_id": turn.id}}
            )
        finally:
            if self._active.get(turn.conversation_id) is turn:
                del self._active[turn.conversation_id]
            turn.emit(event_type, data)
            self._log_turn(turn, outcome, db_status, error, resumed, preamble_used)

    def _terminal(
        self, turn: Turn, outcome: RunOutcome
    ) -> tuple[MessageStatus, str, dict[str, Any], RunError | None]:
        partial = outcome.text or turn.text
        if outcome.status == "completed":
            return (
                "complete",
                "done",
                self._done_payload(turn, outcome, "complete", outcome.text),
                None,
            )
        if outcome.status == "cancelled" and turn.cancel_reason != "shutdown":
            return (
                "cancelled",
                "done",
                self._done_payload(turn, outcome, "cancelled", partial),
                None,
            )
        if outcome.status == "cancelled":
            error = RunError.of(ErrorCode.INTERRUPTED)
        else:
            error = outcome.error or RunError.of(ErrorCode.INTERNAL)
            if error.code is ErrorCode.SESSION_NOT_FOUND:
                error = RunError.of(ErrorCode.INTERNAL, error.message)
        status: MessageStatus = "interrupted" if error.code is ErrorCode.INTERRUPTED else "error"
        data = {
            "code": error.code.value,
            "message": error.message,
            "retryable": error.retryable,
            "resets_at": dt_to_iso(error.resets_at) if error.resets_at else None,
            "partial_text": partial,
        }
        return status, "error", data, error

    @staticmethod
    def _done_payload(turn: Turn, outcome: RunOutcome, status: str, text: str) -> dict[str, Any]:
        return {
            "status": status,
            "assistant_message_id": turn.assistant_message_id,
            "text": text,
            "stop_reason": outcome.stop_reason,
            "usage": asdict(outcome.usage) if outcome.usage else None,
            "cost_usd": outcome.cost_usd,
            "duration_ms": outcome.duration_ms,
            "num_turns": outcome.num_turns,
        }

    def _log_turn(
        self,
        turn: Turn,
        outcome: RunOutcome,
        db_status: str,
        error: RunError | None,
        resumed: bool,
        preamble_used: bool,
    ) -> None:
        end = turn.finished_monotonic or time.monotonic()
        ttft = (
            round((turn.first_text_monotonic - turn.started_monotonic) * 1000)
            if turn.first_text_monotonic
            else None
        )
        usage = outcome.usage
        logger.info(
            "turn finished",
            extra={
                "fields": {
                    "turn_id": turn.id,
                    "conversation_id": turn.conversation_id,
                    "status": db_status,
                    "error_code": error.code.value if error else None,
                    "model": turn.model,
                    "effort": self._settings.effort,
                    "ttft_ms": ttft,
                    "duration_ms": round((end - turn.started_monotonic) * 1000),
                    "input_tokens": usage.input_tokens if usage else None,
                    "output_tokens": usage.output_tokens if usage else None,
                    "cache_read_tokens": usage.cache_read_input_tokens if usage else None,
                    "cost_usd_estimate": outcome.cost_usd,
                    "resumed": resumed,
                    "preamble_used": preamble_used,
                    "children_maxrss_mb": _children_maxrss_mb(),
                }
            },
        )

    # ----- housekeeping -----

    def _evict_expired(self) -> None:
        horizon = time.monotonic() - self._settings.turn_retention_s
        expired = [
            turn_id
            for turn_id, turn in self._turns.items()
            if turn.finished_monotonic is not None and turn.finished_monotonic <= horizon
        ]
        for turn_id in expired:
            del self._turns[turn_id]

    async def _janitor_loop(self) -> None:
        while True:
            await asyncio.sleep(JANITOR_INTERVAL_S)
            self._evict_expired()


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _place_ref(place: Place) -> dict[str, Any]:
    return {"id": place.id, "kind": place.kind, "name": place.name}


def _context_json(context: ClientContext) -> dict[str, Any]:
    return {
        "tz": context.tz,
        "now": context.now.isoformat() if context.now else None,
        "locale": context.locale,
    }


def _children_maxrss_mb() -> float:
    """Largest resident set of any finished child process (the claude CLI), in MiB."""
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024  # bytes on macOS, KiB on Linux
    return round(rss / divisor, 1)
