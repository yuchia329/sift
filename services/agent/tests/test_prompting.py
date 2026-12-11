from __future__ import annotations

from datetime import UTC, datetime

from sift_agent.prompting import (
    ClientContext,
    build_context_block,
    build_history_preamble,
    build_user_prompt,
    make_title,
    system_prompt,
)
from sift_agent.store import MessageRow

NOW = datetime(2026, 12, 5, 21, 4, 5, tzinfo=UTC)


def message(role: str, text: str, minute: int, status: str = "complete") -> MessageRow:
    created = int(datetime(2026, 12, 1, 17, minute, tzinfo=UTC).timestamp() * 1000)
    return MessageRow(
        id=f"m{minute}",
        conversation_id="c",
        turn_id=f"t{minute}",
        role=role,  # type: ignore[arg-type]
        text=text,
        status=status,  # type: ignore[arg-type]
        client_message_id=None,
        meta={},
        created_at=created,
    )


def test_system_prompt_is_static() -> None:
    assert system_prompt("Yu") == system_prompt("Yu")
    assert "Yu" in system_prompt("Yu")
    assert "no tools" in system_prompt()


def test_context_block_uses_phone_time_zone() -> None:
    block = build_context_block(ClientContext(tz="America/Los_Angeles", locale="en_US"), NOW)
    assert "local_time: 2026-12-05 13:04 (Saturday)" in block
    assert "timezone: America/Los_Angeles (UTC-08:00)" in block
    assert "locale: en_US" in block


def test_context_block_handles_half_hour_zones_and_bad_zones() -> None:
    assert "(UTC+05:30)" in build_context_block(ClientContext(tz="Asia/Kolkata"), NOW)
    fallback = build_context_block(ClientContext(tz="Not/AZone"), NOW)
    assert "timezone: UTC (UTC+00:00)" in fallback


def test_user_prompt_puts_preamble_then_context_then_text() -> None:
    prompt = build_user_prompt("hi", ClientContext(tz="UTC"), NOW, preamble="<h>")
    assert prompt.index("<h>") < prompt.index("<context>") < prompt.index("hi")
    assert prompt.endswith("hi")


def test_history_preamble_keeps_recent_finished_messages_in_order() -> None:
    history = [
        message("user", "first", 1),
        message("assistant", "reply one", 2),
        message("user", "second", 3),
        message("assistant", "", 4, status="error"),
        message("assistant", "half", 5, status="interrupted"),
    ]
    preamble = build_history_preamble(history, "UTC")
    assert preamble.startswith("<conversation_history>")
    assert preamble.index("User: first") < preamble.index("Assistant: reply one")
    assert "User: second" in preamble
    assert "half" not in preamble  # interrupted replies are not restored
    trimmed = build_history_preamble(history, "UTC", max_chars=60)
    assert "User: second" in trimmed and "User: first" not in trimmed
    assert build_history_preamble([], "UTC") == ""


def test_make_title() -> None:
    assert make_title("  Lunch   ideas\nnear work ") == "Lunch ideas near work"
    long = make_title("word " * 40)
    assert len(long) <= 60 and long.endswith("…")
    assert make_title("   ") == "New chat"
