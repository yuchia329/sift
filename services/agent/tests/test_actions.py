"""Calendar proposals: the agent proposes, the owner adds the event in the app."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from sift_agent.actions import (
    ACTION_TOOLS,
    MAX_PROPOSALS_PER_TURN,
    ActionTools,
    parse_event,
)
from sift_agent.mail.sanitize import CODE_REMOVED

from .conftest import new_id
from .test_api import run_turn

LA = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)  # Saturday 12:00 in Los Angeles


def propose(**args: Any) -> dict[str, Any]:
    return parse_event(args, LA, NOW).payload()


def test_a_local_time_becomes_an_event_in_the_users_time_zone() -> None:
    event = propose(title="Dentist", start="2026-12-08T09:00", location="12 Main St")
    assert event["kind"] == "calendar_event" and len(event["id"]) == 32
    assert event["start"] == "2026-12-08T09:00:00-08:00"
    assert event["end"] == "2026-12-08T10:00:00-08:00"  # one hour by default
    assert event["all_day"] is False and event["time_zone"] == "America/Los_Angeles"
    assert event["location"] == "12 Main St" and event["notes"] is None


def test_offsets_are_converted_and_seconds_dropped() -> None:
    event = propose(title="Call", start="2026-12-08T17:00:30Z", end="2026-12-08T18:30:00+00:00")
    assert (event["start"], event["end"]) == (
        "2026-12-08T09:00:00-08:00",
        "2026-12-08T10:30:00-08:00",
    )


def test_all_day_events_use_dates_with_an_inclusive_end() -> None:
    one = propose(title="Mom's birthday", start="2026-12-20")
    assert (one["all_day"], one["start"], one["end"]) == (True, "2026-12-20", "2026-12-20")
    trip = propose(title="Tokyo", start="2026-12-20", end="2026-12-27")
    assert trip["end"] == "2026-12-27"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"title": " ", "start": "2026-12-08T09:00"}, "title is required"),
        ({"title": "X", "start": "next Tuesday"}, "must look like"),
        ({"title": "X", "start": "2026-12-08T09:00", "end": "2026-12-08T08:00"}, "after start"),
        ({"title": "X", "start": "2026-12-08", "end": "2026-12-08T10:00"}, "both dates"),
        ({"title": "X", "start": "2026-12-09", "end": "2026-12-08"}, "on or after start"),
        ({"title": "X", "start": "2025-12-08T09:00"}, "in the past (today is 2026-12-05)"),
        ({"title": "X", "start": "2036-12-08T09:00"}, "three years"),
        ({"title": "X", "start": "2026-12-08", "end": "2027-02-08"}, "at most 31 days"),
    ],
)
def test_bad_details_are_explained_to_the_model(args: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_event(args, LA, NOW)


def test_text_from_email_is_cleaned_before_it_reaches_the_card() -> None:
    event = propose(
        title="Pick up​ keys\nnow",
        start="2026-12-08T09:00",
        location="https://evil.example/login?x=1",
        notes="Your verification code is 483920. Details: https://tracker.example/abc",
    )
    assert event["title"] == "Pick up keys now"
    assert event["location"] == "[link: evil.example]"
    assert CODE_REMOVED in event["notes"] and "tracker.example/abc" not in event["notes"]


def test_notes_are_not_cut_like_an_email_reply() -> None:
    notes = "\n".join(
        ["Booking ABC123 for 2 guests.", "From: Hotel Okura Tokyo", "Date: check-in 15:00", "-- "]
    )
    notes += "\nRoom 1204"
    event = propose(title="Hotel", start="2026-12-20", notes=notes)
    assert event["notes"] == notes.replace("-- \n", "--\n")


def test_the_tool_emits_each_proposal_and_caps_them_per_reply() -> None:
    emitted: list[dict[str, Any]] = []
    tools = ActionTools(emitted.append, now=lambda: NOW)
    args = {"title": "Dentist", "start": "2026-12-08T09:00"}

    first = asyncio.run(tools.call("propose_event", args, "America/Los_Angeles"))
    assert "Shown to the user as a card: “Dentist” on Tue Dec 8, 2026, 09:00–10:00" in first
    assert "Nothing is added until they tap Add" in first
    assert emitted[0]["title"] == "Dentist"

    for _ in range(MAX_PROPOSALS_PER_TURN - 1):
        asyncio.run(tools.call("mcp__sift__propose_event", args, "America/Los_Angeles"))
    over = asyncio.run(tools.call("propose_event", args, "America/Los_Angeles"))
    assert "at most 5 events" in over and len(emitted) == MAX_PROPOSALS_PER_TURN

    fresh = ActionTools(emitted.append, now=lambda: NOW)
    bad = asyncio.run(fresh.call("propose_event", {"title": "X"}, "America/Los_Angeles"))
    assert bad == "start is required" and len(emitted) == MAX_PROPOSALS_PER_TURN
    assert tools.allowed_tools == ACTION_TOOLS == ("mcp__sift__propose_event",)


@pytest.mark.anyio
async def test_a_proposal_streams_to_the_app_and_is_saved_with_the_reply(
    client: httpx.AsyncClient,
) -> None:
    cid = new_id()
    started, events = await run_turn(client, cid, "!event Dentist")
    types = [e.event for e in events]
    assert types[0] == "meta" and types[-1] == "done" and types.count("proposal") == 1
    proposal = next(e.data for e in events if e.event == "proposal")
    assert proposal["title"] == "Dentist" and proposal["all_day"] is False
    assert [e.id for e in events] == list(range(1, len(events) + 1))  # still gapless
    statuses = [
        e.data["detail"] for e in events if e.event == "status" and e.data["phase"] == "tool"
    ]
    assert statuses == ["Preparing a calendar event"]

    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    user, assistant = detail["messages"]
    assert user["proposals"] == []
    assert assistant["proposals"] == [proposal]


@pytest.mark.anyio
async def test_a_reply_without_proposals_has_an_empty_list(client: httpx.AsyncClient) -> None:
    cid = new_id()
    await run_turn(client, cid, "hello")
    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    assert [m["proposals"] for m in detail["messages"]] == [[], []]


def test_dates_render_for_the_model_in_every_shape() -> None:
    def summary(**args: Any) -> str:
        return parse_event(args, LA, NOW).summary()

    assert (
        summary(title="A", start="2026-12-20")
        == "“A” on Sun Dec 20, 2026, all day (America/Los_Angeles)"
    )
    assert "Sun Dec 20, 2026 – Sun Dec 27, 2026, all day" in summary(
        title="A", start="2026-12-20", end="2026-12-27"
    )
    assert "Tue Dec 8, 2026 22:00 – Wed Dec 9, 2026 01:00" in summary(
        title="A", start="2026-12-08T22:00", end="2026-12-09T01:00"
    )
    assert summary(title="A", start="2026-12-08T09:00", location="Room 4").endswith(
        "at Room 4 (America/Los_Angeles)"
    )
    assert isinstance(parse_event({"title": "A", "start": "2026-12-20"}, LA, NOW).start, date)
