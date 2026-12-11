"""The turn manager's invariants (see the docstring of sift_agent/turns.py)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from sift_agent.config import Settings
from sift_agent.prompting import ClientContext
from sift_agent.runner.base import (
    ErrorCode,
    RunError,
    RunOutcome,
    RunRequest,
    RunSink,
)
from sift_agent.runner.fake import FakeRunner
from sift_agent.store import Store
from sift_agent.turns import (
    ConversationBusy,
    HourlyLimit,
    ServerBusy,
    ShuttingDown,
    Turn,
    TurnEvent,
    TurnManager,
)

from .conftest import make_settings, new_id

pytestmark = pytest.mark.anyio

CONTEXT = ClientContext(tz="UTC")


@pytest.fixture
async def make_manager(tmp_path: Path, store: Store) -> AsyncIterator[Callable[..., TurnManager]]:
    managers: list[TurnManager] = []

    def factory(runner: Any = None, **overrides: Any) -> TurnManager:
        settings: Settings = make_settings(tmp_path, **overrides)
        manager = TurnManager(
            store=store, runner=runner or FakeRunner(words_per_second=2000), settings=settings
        )
        manager.start()
        managers.append(manager)
        return manager

    yield factory
    for manager in managers:
        await manager.shutdown(grace=1)


async def start(manager: TurnManager, text: str, cid: str | None = None, cmid: str | None = None):
    records, created = await manager.start_turn(
        conversation_id=cid or new_id(),
        text=text,
        client_message_id=cmid or new_id(),
        context=CONTEXT,
    )
    turn = manager.get_turn(records.turn_id)
    assert turn is not None
    return records, created, turn


async def collect(turn: Turn, after: int = 0) -> list[TurnEvent]:
    return [event async for event in turn.subscribe(after)]


def assert_well_formed(events: list[TurnEvent]) -> None:
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert events[0].type == "meta"
    terminal = [e for e in events if e.type in ("done", "error")]
    assert terminal == [events[-1]]


async def test_events_are_gapless_and_end_with_one_terminal(make_manager) -> None:
    manager = make_manager()
    _, created, turn = await start(manager, "hello there")
    assert created
    events = await collect(turn)
    assert_well_formed(events)
    assert events[1].data == {"phase": "starting", "detail": None}
    deltas = "".join(e.data["text"] for e in events if e.type == "delta")
    assert deltas == "You said: hello there"
    assert events[-1].type == "done"
    assert events[-1].data["status"] == "complete"
    assert events[-1].data["text"] == deltas


async def test_result_is_persisted_and_released_before_the_terminal_event(
    make_manager, store: Store
) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "hi")
    async for event in turn.subscribe():
        if event.type == "done":
            # At the moment a client sees `done`, the conversation is free and saved.
            assert manager.active_turn(records.conversation_id) is None
            messages = await store.list_messages(records.conversation_id)
            assert (messages[-1].status, messages[-1].text) == ("complete", "You said: hi")
    _, created, _ = await start(manager, "next", cid=records.conversation_id)
    assert created


async def test_a_conversation_runs_one_turn_at_a_time(make_manager) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "!slow 5")
    with pytest.raises(ConversationBusy) as busy:
        await start(manager, "again", cid=records.conversation_id)
    assert busy.value.details == {"active_turn_id": turn.id}
    manager.cancel_turn(turn.id)
    await collect(turn)


async def test_global_concurrency_and_hourly_limits(make_manager) -> None:
    manager = make_manager(max_concurrent_turns=1, max_turns_per_hour=2)
    _, _, slow = await start(manager, "!slow 5")
    with pytest.raises(ServerBusy) as busy:
        await start(manager, "other conversation")
    assert busy.value.retry_after == 5
    manager.cancel_turn(slow.id)
    await collect(slow)
    _, _, second = await start(manager, "two")
    await collect(second)
    with pytest.raises(HourlyLimit) as limited:
        await start(manager, "three")
    assert limited.value.retry_after is not None and 0 < limited.value.retry_after <= 3601


async def test_repeated_client_message_id_returns_the_same_turn(make_manager) -> None:
    manager = make_manager()
    cid, cmid = new_id(), new_id()
    first, created, turn = await start(manager, "hi", cid=cid, cmid=cmid)
    await collect(turn)
    again, created_again, _ = await start(manager, "hi", cid=cid, cmid=cmid)
    assert created and not created_again
    assert again == first


async def test_cancel_keeps_partial_text(make_manager, store: Store) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "!slow 10")
    async for event in turn.subscribe():
        if event.type == "delta":
            assert manager.cancel_turn(turn.id)
            break
    events = await collect(turn)
    done = events[-1]
    assert (done.type, done.data["status"]) == ("done", "cancelled")
    assert done.data["text"].startswith("1")
    messages = await store.list_messages(records.conversation_id)
    assert (messages[-1].status, messages[-1].text) == ("cancelled", done.data["text"])


async def test_runner_error_becomes_error_event_and_row(make_manager, store: Store) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "!error rate_limited")
    events = await collect(turn)
    assert_well_formed(events)
    error = events[-1]
    assert error.type == "error"
    assert error.data["code"] == "rate_limited"
    assert error.data["retryable"] is True
    assert error.data["resets_at"] is not None
    assert any(e.type == "rate_limit" and e.data["status"] == "rejected" for e in events)
    assert manager.rate_limit is not None and manager.rate_limit.status == "rejected"
    messages = await store.list_messages(records.conversation_id)
    assert messages[-1].status == "error"
    assert messages[-1].meta["error"]["code"] == "rate_limited"


async def test_runner_crash_is_contained(make_manager, store: Store) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "!crash")
    events = await collect(turn)
    assert_well_formed(events)
    assert events[-1].data["code"] == "internal"
    assert events[-1].data["partial_text"].startswith("This reply will crash")
    assert manager.active_turn(records.conversation_id) is None
    messages = await store.list_messages(records.conversation_id)
    assert messages[-1].status == "error"


async def test_next_turn_resumes_the_session(make_manager) -> None:
    runner = FakeRunner(words_per_second=2000)
    manager = make_manager(runner)
    records, _, first = await start(manager, "remember 42")
    await collect(first)
    _, _, second = await start(manager, "!recall", cid=records.conversation_id)
    events = await collect(second)
    assert runner.requests[1].resume_session_id is not None
    assert "<conversation_history>" not in runner.requests[1].prompt
    assert "From the session, your previous message was: remember 42" in events[-1].data["text"]


async def test_missing_transcript_falls_back_to_a_history_preamble(
    make_manager, store: Store
) -> None:
    runner = FakeRunner(words_per_second=2000)
    manager = make_manager(runner)
    records, _, first = await start(manager, "remember 42")
    await collect(first)
    runner.sessions.clear()  # Claude Code pruned the transcript
    _, _, second = await start(manager, "!recall", cid=records.conversation_id)
    events = await collect(second)
    assert runner.requests[1].resume_session_id is None
    assert "<conversation_history>" in runner.requests[1].prompt
    assert "restored history, your previous message was: remember 42" in events[-1].data["text"]
    messages = await store.list_messages(records.conversation_id)
    assert messages[-1].meta["preamble_used"] is True


class ResumeFailsOnce(FakeRunner):
    """The transcript check passes, but the CLI cannot find the session."""

    def session_exists(self, session_id: str) -> bool:
        return True

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        if req.resume_session_id is not None:
            self.requests.append(req)
            return RunOutcome(
                status="failed",
                text="",
                error=RunError.of(ErrorCode.SESSION_NOT_FOUND, "No conversation found"),
            )
        return await super().run(req, sink, cancel)


async def test_session_not_found_is_retried_once_without_resume(make_manager) -> None:
    runner = ResumeFailsOnce(words_per_second=2000)
    manager = make_manager(runner)
    records, _, first = await start(manager, "one")
    await collect(first)
    _, _, second = await start(manager, "two", cid=records.conversation_id)
    events = await collect(second)
    assert events[-1].type == "done"
    assert [r.resume_session_id is None for r in runner.requests] == [True, False, True]
    assert "<conversation_history>" in runner.requests[-1].prompt


async def test_shutdown_interrupts_and_persists(make_manager, store: Store) -> None:
    manager = make_manager()
    records, _, turn = await start(manager, "!slow 30")
    async for event in turn.subscribe():
        if event.type == "delta":
            break
    await manager.shutdown(grace=5)
    events = await collect(turn)
    assert_well_formed(events)
    assert (events[-1].type, events[-1].data["code"]) == ("error", "interrupted")
    messages = await store.list_messages(records.conversation_id)
    assert messages[-1].status == "interrupted"
    assert messages[-1].text.startswith("1")
    with pytest.raises(ShuttingDown):
        await start(manager, "too late")


async def test_shutdown_cancels_a_runner_that_ignores_cancel(make_manager, store: Store) -> None:
    class Stubborn(FakeRunner):
        async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
            sink.on_text("stuck")
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

    manager = make_manager(Stubborn())
    records, _, turn = await start(manager, "hi")
    await asyncio.sleep(0.05)
    await manager.shutdown(grace=0.2)
    events = await collect(turn)
    assert (events[-1].type, events[-1].data["code"]) == ("error", "interrupted")
    assert events[-1].data["partial_text"] == "stuck"
    messages = await store.list_messages(records.conversation_id)
    assert messages[-1].status == "interrupted"


async def test_subscribers_can_come_and_go(make_manager) -> None:
    manager = make_manager()
    _, _, turn = await start(manager, "!slow 1")

    async def read_two() -> None:
        count = 0
        async for _event in turn.subscribe():
            count += 1
            if count == 2:
                await asyncio.sleep(3600)  # stuck until cancelled

    reader = asyncio.create_task(read_two())
    await asyncio.sleep(0.3)
    reader.cancel()  # like a phone dropping off the network
    events = await collect(turn)
    assert_well_formed(events)
    assert events[-1].type == "done"
    replay = await collect(turn, after=3)
    assert [e.seq for e in replay] == list(range(4, len(events) + 1))
    assert await collect(turn, after=len(events)) == []


async def test_finished_turns_expire(make_manager) -> None:
    manager = make_manager(turn_retention_s=0)
    _, _, turn = await start(manager, "hi")
    await collect(turn)
    assert manager.get_turn(turn.id) is None


async def test_delete_is_refused_while_running_and_removes_sessions(make_manager) -> None:
    runner = FakeRunner(words_per_second=2000)
    manager = make_manager(runner)
    records, _, turn = await start(manager, "!slow 5")
    with pytest.raises(ConversationBusy):
        await manager.delete_conversation(records.conversation_id)
    manager.cancel_turn(turn.id)
    await collect(turn)
    assert runner.sessions
    assert await manager.delete_conversation(records.conversation_id) is True
    assert runner.sessions == {}
    assert manager.get_turn(turn.id) is None
    assert await manager.delete_conversation(records.conversation_id) is False
