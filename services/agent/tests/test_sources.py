"""Sources: the emails the agent was shown for a reply, listed under it in the app."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from sift_agent.app import create_app
from sift_agent.config import Settings
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import Address, MailItem
from sift_agent.mail.tools import MailToolkitSource, MailTools, SourceKey
from sift_agent.runner.base import RunOutcome, RunRequest, RunSink
from sift_agent.runner.fake import FakeRunner
from sift_agent.store import TurnRecords
from sift_agent.toolkit import TurnToolkit
from sift_agent.turns import MAX_SOURCES, Turn, _TurnSink

from .conftest import AUTH, make_settings, new_id, parse_sse, turn_body
from .test_api import run_turn

T0 = datetime(2026, 11, 2, 17, 5, tzinfo=UTC)
PUBLIC_FIELDS = {"id", "opened", "date", "sender", "subject", "mailbox"}  # never the text

ITEMS = [
    MailItem(
        provider_id="1",
        date=T0,
        subject="Water heater replacement",
        sender=Address("Leasing Office", "leasing@apts.com"),
        to=[Address("Me", "me@example.com")],
        body="The water heater in unit 4B will be replaced on Tuesday."
        "\nPortal: https://apts.com/portal?token=S3CRETtoken",
        thread_id="heater",
    ),
    MailItem(
        provider_id="2",
        date=T0 - timedelta(days=3),
        subject="Water heater noise",
        sender=Address("Leasing Office", "leasing@apts.com"),
        body="We heard the water heater in 4B is noisy.",
        thread_id="heater",
    ),
    MailItem(
        provider_id="3",
        date=T0 - timedelta(days=9),
        subject="Lunch",
        sender=Address("Sam", "sam@example.com"),
        body="See you at noon.",
    ),
]


def seed(path: Path, items: list[MailItem] = ITEMS) -> MailIndex:
    index = MailIndex.open(path)
    index.ensure_account("gmail", "gmail", "Gmail")
    index.upsert("gmail", items)
    index.record_sync("gmail", error=None)
    return index


def source(n: int, *, opened: bool) -> dict[str, Any]:
    return {
        "id": f"e{n}",
        "opened": opened,
        "date": "2026-11-02T17:05:00.000Z",
        "sender": {"name": "Sam", "email": "sam@example.com"},
        "subject": f"Email {n}",
        "mailbox": "Gmail",
    }


def key(n: int) -> SourceKey:
    return ("gmail", str(n))


def reader(path: Path) -> MailIndex:
    index = MailIndex.open_readonly(path)
    assert index is not None
    return index


@pytest.mark.anyio
async def test_the_mail_tools_report_the_emails_they_show_the_agent(tmp_path: Path) -> None:
    seed(tmp_path / "index.db")
    seen: list[tuple[dict[str, Any], SourceKey]] = []
    toolkit = TurnToolkit(
        MailTools(reader(tmp_path / "index.db")), None, on_source=lambda s, k: seen.append((s, k))
    )

    await toolkit.call("mcp__sift__search_email", {"query": "water heater"}, "Asia/Tokyo")
    assert {(s["subject"], s["opened"], k) for s, k in seen} == {
        ("Water heater replacement", False, ("gmail", "1")),
        ("Water heater noise", False, ("gmail", "2")),
    }
    first = next(s for s, _ in seen if s["subject"] == "Water heater replacement")
    assert first["sender"] == {"name": "Leasing Office", "email": "leasing@apts.com"}
    assert first["mailbox"] == "Gmail" and first["date"] == "2026-11-02T17:05:00.000Z"
    assert set(first) == PUBLIC_FIELDS

    seen.clear()
    await toolkit.call("get_email", {"id": first["id"]}, "UTC")
    # read in full; then the rest of its thread, whose sender, date and subject it was shown
    assert [(s["subject"], s["opened"], k) for s, k in seen] == [
        ("Water heater replacement", True, ("gmail", "1")),
        ("Water heater noise", False, ("gmail", "2")),
    ]
    await toolkit.call("count_emails", {"query": "water"}, "UTC")  # counts show no email
    await toolkit.call("mail_accounts", {}, "UTC")
    assert len(seen) == 2


@pytest.mark.anyio
async def test_a_get_email_that_fails_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(tmp_path / "index.db")

    def unreadable(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk I/O error")

    monkeypatch.setattr(MailIndex, "thread", unreadable)  # fails after the email was found
    seen: list[dict[str, Any]] = []
    text = await MailTools(reader(tmp_path / "index.db")).call(
        "get_email", {"id": "e1"}, on_source=lambda s, k: seen.append(s)
    )
    assert "could not be read" in text and "unit 4B" not in text
    assert seen == []  # the agent saw nothing, so nothing is listed under the reply


def test_a_reply_lists_each_email_once_and_at_most_max_sources_of_each_kind() -> None:
    records = TurnRecords(
        turn_id=new_id(), conversation_id=new_id(), user_message_id=new_id(),
        assistant_message_id=new_id(),
    )  # fmt: skip
    turn = Turn(records, model="test")
    sink = _TurnSink(None, turn)  # type: ignore[arg-type]
    for n in range(MAX_SOURCES + 10):
        sink.on_source(source(n, opened=False), key(n))
    sink.on_source(source(0, opened=False), key(0))  # found again: nothing new
    assert len(turn.sources) == MAX_SOURCES and len(turn.events) == MAX_SOURCES

    sink.on_source(source(3, opened=True), key(3))  # found by a search, then opened: sent again
    assert turn.sources["e3"]["opened"] and turn.events[-1].data == source(3, opened=True)
    sink.on_source(source(3, opened=False), key(3))
    assert len(turn.events) == MAX_SOURCES + 1

    for n in range(100, 100 + MAX_SOURCES + 5):
        sink.on_source(source(n, opened=True), key(n))
    assert sum(s["opened"] for s in turn.sources.values()) == MAX_SOURCES
    events = len(turn.events)
    sink.on_source(source(4, opened=True), key(4))  # opened past the cap: stays found
    assert not turn.sources["e4"]["opened"] and len(turn.events) == events
    assert len(turn.sources) <= 2 * MAX_SOURCES
    assert [e.seq for e in turn.events] == list(range(1, len(turn.events) + 1))
    assert set(turn.source_keys) == set(turn.sources) and turn.source_keys["e3"] == ["gmail", "3"]

    turn.finalizing = True
    sink.on_source(source(999, opened=True), key(999))
    assert "e999" not in turn.sources


def test_a_saved_source_opens_the_same_email_after_the_index_is_rebuilt(tmp_path: Path) -> None:
    before = seed(tmp_path / "before.db")
    stored = before.get_by_key("gmail", "1")
    assert stored is not None
    listed = f"e{stored.hit.id}"
    after = seed(tmp_path / "after.db", ITEMS[::-1])  # synced again, in another order
    moved = after.get(stored.hit.id)
    assert moved is not None and moved.hit.subject == "Lunch"  # the old id names another email

    tools = MailTools(after)
    email = tools.source_email(listed, ("gmail", "1"))
    assert email is not None
    assert email["id"] == listed and email["subject"] == "Water heater replacement"
    assert tools.source_email(listed, ("gmail", "404")) is None
    assert tools.source_email(listed, ("outlook", "1")) is None


@pytest.fixture
def mail_settings(tmp_path: Path) -> Settings:
    settings = make_settings(tmp_path)
    seed(settings.index_path)
    return settings


@pytest.fixture
async def mail_client(mail_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(mail_settings, runner=FakeRunner(words_per_second=5000))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as http:
            yield http


def source_url(cid: str, mid: str, sid: str) -> str:
    return f"/v1/conversations/{cid}/messages/{mid}/sources/{sid}"


@pytest.mark.anyio
async def test_sources_stream_with_the_reply_and_are_saved_with_it(
    mail_client: httpx.AsyncClient,
) -> None:
    cid = new_id()
    started, events = await run_turn(mail_client, cid, "!read water heater")
    assert [e.id for e in events] == list(range(1, len(events) + 1))  # still gapless
    streamed = [e.data for e in events if e.event == "source"]
    assert [s["opened"] for s in streamed] == [False, False, True]  # found twice, one opened
    opened = streamed[-1]
    assert opened == {**next(s for s in streamed if s["id"] == opened["id"]), "opened": True}
    assert events[-1].event == "done" and "The best match is" in events[-1].data["text"]

    detail = (await mail_client.get(f"/v1/conversations/{cid}")).json()
    user, reply = detail["messages"]
    assert user["sources"] == []
    final = {s["id"]: s for s in streamed}  # the last version of each, in first-seen order
    assert reply["sources"] == list(final.values())
    assert all(set(s) == PUBLIC_FIELDS for s in streamed + reply["sources"])  # keys stay put
    assert "source_keys" not in reply


@pytest.mark.anyio
async def test_only_the_emails_a_reply_lists_can_be_opened(
    mail_client: httpx.AsyncClient, mail_settings: Settings
) -> None:
    cid = new_id()
    started, events = await run_turn(mail_client, cid, "!read water heater")
    mid = started["assistant_message_id"]
    listed = [e.data["id"] for e in events if e.event == "source"]

    response = await mail_client.get(source_url(cid, mid, listed[0]))
    assert response.status_code == 200
    email = response.json()
    assert email["id"] == listed[0]
    assert email["subject"] in {"Water heater replacement", "Water heater noise"}
    assert email["sender"] == {"name": "Leasing Office", "email": "leasing@apts.com"}
    assert email["mailbox"] == "Gmail" and "water heater" in email["body"]

    replacement = next(
        s["id"] for s in [e.data for e in events if e.event == "source"]
        if s["subject"] == "Water heater replacement"
    )  # fmt: skip
    body = (await mail_client.get(source_url(cid, mid, replacement))).json()["body"]
    assert "[link: apts.com]" in body and "S3CRET" not in body  # cleaned, as the agent saw it
    assert (await mail_client.get(source_url(cid, mid, replacement))).json()["to"] == [
        {"name": "Me", "email": "me@example.com"}
    ]

    lunch = "e3"  # in the index, but not used by this reply
    assert lunch not in listed
    for url in (
        source_url(cid, mid, lunch),
        source_url(cid, started["user_message_id"], listed[0]),
        source_url(cid, new_id(), listed[0]),
        source_url(new_id(), mid, listed[0]),
    ):
        response = await mail_client.get(url)
        assert response.status_code == 404, url
        assert response.json()["error"]["code"] == "source_not_found"
    assert (await mail_client.get(source_url(cid, "not-a-uuid", listed[0]))).status_code == 422

    MailIndex.open(mail_settings.index_path).delete("gmail", ["1"])  # gone at the provider
    response = await mail_client.get(source_url(cid, mid, replacement))
    assert response.status_code == 404
    assert "no longer in the mail index" in response.json()["error"]["message"]


@pytest.mark.anyio
async def test_turns_and_the_sources_endpoint_read_the_index_off_the_event_loop(
    mail_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.current_thread()
    on_loop: list[bool] = []
    original = MailToolkitSource.__call__

    def watched(self: MailToolkitSource) -> MailTools | None:
        on_loop.append(threading.current_thread() is loop_thread)
        return original(self)

    monkeypatch.setattr(MailToolkitSource, "__call__", watched)
    cid = new_id()
    started, events = await run_turn(mail_client, cid, "!read water heater")
    listed = [e.data["id"] for e in events if e.event == "source"]
    url = source_url(cid, started["assistant_message_id"], listed[0])
    assert (await mail_client.get(url)).status_code == 200
    assert on_loop == [False, False]  # the turn's tools, then the email: both in a thread


class SearchThenWait(FakeRunner):
    """Searches, then waits: the reply is live and not saved yet."""

    def __init__(self) -> None:
        super().__init__(words_per_second=5000)
        self.searched = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        assert req.toolkit is not None
        await req.toolkit.call("mcp__sift__search_email", {"query": "lunch"}, req.client_tz)
        self.searched.set()
        await self.release.wait()
        sink.on_text("Lunch is at noon.")
        return RunOutcome(status="completed", text="Lunch is at noon.", stop_reason="end_turn")


@pytest.mark.anyio
async def test_a_source_opens_while_the_reply_is_still_being_written(
    mail_settings: Settings,
) -> None:
    runner = SearchThenWait()
    app = create_app(mail_settings, runner=runner)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as http:
            cid = new_id()
            started = (
                await http.post(f"/v1/conversations/{cid}/turns", json=turn_body("hi"))
            ).json()
            mid = started["assistant_message_id"]
            await asyncio.wait_for(runner.searched.wait(), 5)
            assert (await http.get(source_url(cid, mid, "e3"))).json()["subject"] == "Lunch"
            runner.release.set()
            stream = await http.get(f"/v1/turns/{started['turn_id']}/events")
            assert parse_sse(stream.text).events[-1].event == "done"
            assert (await http.get(source_url(cid, mid, "e3"))).status_code == 200  # saved


@pytest.mark.anyio
async def test_without_mail_a_reply_has_no_sources(client: httpx.AsyncClient) -> None:
    cid = new_id()
    _, events = await run_turn(client, cid, "!read water heater")
    assert "No mail index yet" in events[-1].data["text"]
    assert not [e for e in events if e.event == "source"]
    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    assert [m["sources"] for m in detail["messages"]] == [[], []]
