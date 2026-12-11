from __future__ import annotations

from pathlib import Path

import pytest

from sift_agent.store import Store

from .conftest import new_id

pytestmark = pytest.mark.anyio


async def begin(store: Store, conversation_id: str, text: str = "hello", now_ms: int = 1000):
    return await store.begin_turn(
        conversation_id=conversation_id,
        turn_id=new_id(),
        user_message_id=new_id(),
        assistant_message_id=new_id(),
        user_text=text,
        client_message_id=new_id(),
        client_context={"tz": "UTC"},
        title_if_new=f"title {text}",
        now_ms=now_ms,
    )


async def test_begin_turn_creates_conversation_and_both_messages(store: Store) -> None:
    cid = new_id()
    records = await begin(store, cid, "first question")
    conversation = await store.get_conversation(cid)
    assert conversation is not None
    assert conversation.title == "title first question"
    assert conversation.sdk_session_id is None
    messages = await store.list_messages(cid)
    assert [(m.role, m.status, m.text) for m in messages] == [
        ("user", "complete", "first question"),
        ("assistant", "streaming", ""),
    ]
    assert messages[1].id == records.assistant_message_id
    assert messages[0].meta == {"client_context": {"tz": "UTC"}}


async def test_second_turn_keeps_title_and_bumps_updated_at(store: Store) -> None:
    cid = new_id()
    await begin(store, cid, "one", now_ms=1000)
    await begin(store, cid, "two", now_ms=5000)
    conversation = await store.get_conversation(cid)
    assert conversation is not None
    assert conversation.title == "title one"
    assert conversation.updated_at == 5000


async def test_finish_assistant_updates_text_status_and_session(store: Store) -> None:
    cid = new_id()
    records = await begin(store, cid)
    await store.finish_assistant(
        message_id=records.assistant_message_id,
        conversation_id=cid,
        text="the answer",
        status="complete",
        meta={"usage": {"output_tokens": 3}},
        session_id="session-1234",
        now_ms=9000,
    )
    messages = await store.list_messages(cid)
    assert (messages[1].text, messages[1].status) == ("the answer", "complete")
    assert messages[1].meta == {"usage": {"output_tokens": 3}}
    conversation = await store.get_conversation(cid)
    assert conversation is not None
    assert (conversation.sdk_session_id, conversation.updated_at) == ("session-1234", 9000)


async def test_client_message_id_lookup(store: Store) -> None:
    cid = new_id()
    records = await store.begin_turn(
        conversation_id=cid,
        turn_id="t1",
        user_message_id="u1",
        assistant_message_id="a1",
        user_text="hi",
        client_message_id="c1",
        client_context={},
        title_if_new="hi",
        now_ms=1,
    )
    found = await store.find_turn_by_client_message_id(cid, "c1")
    assert found == records
    assert await store.find_turn_by_client_message_id(cid, "other") is None
    assert await store.find_turn_by_client_message_id(new_id(), "c1") is None


async def test_list_conversations_orders_previews_and_pages(store: Store) -> None:
    ids = [new_id() for _ in range(3)]
    for index, cid in enumerate(ids):
        await begin(store, cid, f"message {index}", now_ms=1000 * (index + 1))
    page = await store.list_conversations(limit=2)
    assert [row.id for row in page] == [ids[2], ids[1]]
    assert page[0].preview == "message 2"  # the empty assistant placeholder is skipped
    rest = await store.list_conversations(limit=2, before_ms=page[-1].updated_at)
    assert [row.id for row in rest] == [ids[0]]


async def test_delete_cascades_and_returns_session(store: Store) -> None:
    cid = new_id()
    records = await begin(store, cid)
    await store.finish_assistant(
        message_id=records.assistant_message_id,
        conversation_id=cid,
        text="x",
        status="complete",
        meta={},
        session_id="session-abcdef",
        now_ms=2,
    )
    assert await store.delete_conversation(cid) == (True, "session-abcdef")
    assert await store.get_conversation(cid) is None
    assert await store.list_messages(cid) == []
    assert await store.delete_conversation(cid) == (False, None)


async def test_sweep_marks_streaming_rows_interrupted(store: Store) -> None:
    cid = new_id()
    await begin(store, cid)
    assert await store.sweep_stale_streaming() == 1
    messages = await store.list_messages(cid)
    assert messages[1].status == "interrupted"
    assert await store.sweep_stale_streaming() == 0


async def test_reopening_keeps_data_and_schema(tmp_path: Path) -> None:
    path = tmp_path / "again.db"
    first = await Store.open(path)
    cid = new_id()
    await begin(first, cid)
    await first.close()
    second = await Store.open(path)
    try:
        assert await second.get_conversation(cid) is not None
    finally:
        await second.close()
