from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import httpx
import pytest

from sift_agent.app import create_app
from sift_agent.runner.fake import FakeRunner

from .conftest import AUTH, TOKEN, make_settings, new_id, parse_sse, turn_body

pytestmark = pytest.mark.anyio


async def run_turn(client: httpx.AsyncClient, cid: str, text: str):
    started = await client.post(f"/v1/conversations/{cid}/turns", json=turn_body(text))
    assert started.status_code == 202, started.text
    turn_id = started.json()["turn_id"]
    stream = await client.get(f"/v1/turns/{turn_id}/events")
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    return started.json(), parse_sse(stream.text).events


async def test_healthz_needs_no_token(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz", headers={"Authorization": ""})
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token"}, {"Authorization": f"Basic {TOKEN}"}],
)
async def test_everything_else_needs_the_token(tmp_path: Path, headers: dict[str, str]) -> None:
    app = create_app(make_settings(tmp_path), runner=FakeRunner())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sift.test") as http:
            for path in ("/v1/status", "/v1/conversations", "/docs", "/nope"):
                response = await http.get(path, headers=headers)
                assert response.status_code == 401
                assert response.json()["error"]["code"] == "unauthorized"
                assert response.headers["www-authenticate"] == "Bearer"


async def test_status(client: httpx.AsyncClient) -> None:
    body = (await client.get("/v1/status")).json()
    assert body["runner"] == "fake"
    assert body["active_turns"] == 0
    assert body["rate_limit"] is None
    assert body["last_run"] is None
    await run_turn(client, new_id(), "hi")
    last_run = (await client.get("/v1/status")).json()["last_run"]
    assert last_run["tools"] == ["mcp__sift__propose_event"]  # no mailbox: only the action tool
    assert last_run["api_key_source"] == "none"


async def test_full_turn_round_trip(client: httpx.AsyncClient) -> None:
    cid = new_id()
    started, events = await run_turn(client, cid, "Hello SIFT")
    assert [e.id for e in events] == list(range(1, len(events) + 1))
    assert events[0].event == "meta"
    assert events[0].data["assistant_message_id"] == started["assistant_message_id"]
    done = events[-1]
    assert done.event == "done"
    assert done.data["text"] == "You said: Hello SIFT"

    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    assert detail["conversation"]["title"] == "Hello SIFT"
    assert detail["active_turn"] is None
    assert [(m["role"], m["status"], m["text"]) for m in detail["messages"]] == [
        ("user", "complete", "Hello SIFT"),
        ("assistant", "complete", "You said: Hello SIFT"),
    ]
    assert detail["messages"][0]["created_at"].endswith("Z")

    listing = (await client.get("/v1/conversations")).json()
    assert listing["conversations"][0]["id"] == cid
    assert listing["conversations"][0]["preview"] == "You said: Hello SIFT"
    assert listing["conversations"][0]["active_turn_id"] is None
    assert listing["next_before"] is None


async def test_replay_with_after_and_last_event_id(client: httpx.AsyncClient) -> None:
    started, events = await run_turn(client, new_id(), "one two three")
    turn_id = started["turn_id"]
    after = parse_sse((await client.get(f"/v1/turns/{turn_id}/events?after=3")).text).events
    assert [e.id for e in after] == [e.id for e in events[3:]]
    header = await client.get(f"/v1/turns/{turn_id}/events?after=1", headers={"Last-Event-ID": "4"})
    assert [e.id for e in parse_sse(header.text).events] == [e.id for e in events[4:]]


async def test_repeated_post_is_idempotent(client: httpx.AsyncClient) -> None:
    cid = new_id()
    body = turn_body("same message")
    first = await client.post(f"/v1/conversations/{cid}/turns", json=body)
    second = await client.post(f"/v1/conversations/{cid}/turns", json=body)
    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json() == second.json()
    await client.get(f"/v1/turns/{first.json()['turn_id']}/events")
    messages = (await client.get(f"/v1/conversations/{cid}")).json()["messages"]
    assert len(messages) == 2


async def test_busy_cancel_and_active_turn(client: httpx.AsyncClient) -> None:
    cid = new_id()
    started = (
        await client.post(f"/v1/conversations/{cid}/turns", json=turn_body("!slow 5"))
    ).json()
    busy = await client.post(f"/v1/conversations/{cid}/turns", json=turn_body("again"))
    assert busy.status_code == 409
    assert busy.json()["error"]["code"] == "conversation_busy"
    assert busy.json()["error"]["details"] == {"active_turn_id": started["turn_id"]}

    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    assert detail["active_turn"]["id"] == started["turn_id"]
    assert detail["messages"][-1]["status"] == "streaming"
    listing = (await client.get("/v1/conversations")).json()
    assert listing["conversations"][0]["active_turn_id"] == started["turn_id"]

    assert (await client.delete(f"/v1/conversations/{cid}")).status_code == 409
    await asyncio.sleep(0.3)
    cancel = await client.post(f"/v1/turns/{started['turn_id']}/cancel")
    assert (cancel.status_code, cancel.json()) == (202, {"accepted": True})
    events = parse_sse((await client.get(f"/v1/turns/{started['turn_id']}/events")).text).events
    assert events[-1].event == "done"
    assert events[-1].data["status"] == "cancelled"
    detail = (await client.get(f"/v1/conversations/{cid}")).json()
    assert detail["messages"][-1]["status"] == "cancelled"


async def test_error_turn_is_reported_in_history(client: httpx.AsyncClient) -> None:
    cid = new_id()
    _, events = await run_turn(client, cid, "!error auth_failed")
    assert events[-1].event == "error"
    assert events[-1].data["code"] == "auth_failed"
    assert events[-1].data["retryable"] is False
    message = (await client.get(f"/v1/conversations/{cid}")).json()["messages"][-1]
    assert message["status"] == "error"
    assert message["error"]["code"] == "auth_failed"


async def test_delete(client: httpx.AsyncClient) -> None:
    cid = new_id()
    await run_turn(client, cid, "bye")
    assert (await client.delete(f"/v1/conversations/{cid}")).status_code == 204
    missing = await client.get(f"/v1/conversations/{cid}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "conversation_not_found"
    assert (await client.delete(f"/v1/conversations/{cid}")).status_code == 404


async def test_unknown_turn_is_a_plain_404(client: httpx.AsyncClient) -> None:
    response = await client.get(f"/v1/turns/{uuid.uuid4()}/events")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == "turn_not_found"
    assert (await client.post(f"/v1/turns/{uuid.uuid4()}/cancel")).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        turn_body("   "),
        turn_body("hi", client_message_id="not-a-uuid"),
        turn_body("hi", client_context={}),
        {"text": "missing fields"},
    ],
)
async def test_invalid_turn_requests(client: httpx.AsyncClient, body: dict) -> None:
    response = await client.post(f"/v1/conversations/{new_id()}/turns", json=body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "missing fields" not in response.text  # submitted values are never echoed


async def test_too_long_message(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, max_message_chars=10), runner=FakeRunner())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", headers=AUTH) as h:
            response = await h.post(f"/v1/conversations/{new_id()}/turns", json=turn_body("x" * 11))
            assert response.status_code == 422
            assert "at most 10" in response.json()["error"]["message"]


async def test_hourly_limit_sets_retry_after(tmp_path: Path) -> None:
    app = create_app(
        make_settings(tmp_path, max_turns_per_hour=1, fake_words_per_second=2000),
        runner=FakeRunner(words_per_second=2000),
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", headers=AUTH) as h:
            first = await h.post(f"/v1/conversations/{new_id()}/turns", json=turn_body("a"))
            await h.get(f"/v1/turns/{first.json()['turn_id']}/events")
            limited = await h.post(f"/v1/conversations/{new_id()}/turns", json=turn_body("b"))
            assert limited.status_code == 429
            assert limited.json()["error"]["code"] == "hourly_limit"
            assert int(limited.headers["retry-after"]) > 0


async def test_unknown_routes_and_docs_are_404_with_error_body(client: httpx.AsyncClient) -> None:
    for path in ("/docs", "/openapi.json", "/v1/nope"):
        response = await client.get(path)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


async def test_list_pagination(client: httpx.AsyncClient) -> None:
    for index in range(3):
        await run_turn(client, new_id(), f"chat {index}")
        await asyncio.sleep(0.005)  # distinct updated_at milliseconds
    page = (await client.get("/v1/conversations?limit=2")).json()
    assert len(page["conversations"]) == 2
    assert page["next_before"] is not None
    rest = (await client.get("/v1/conversations", params={"before": page["next_before"]})).json()
    assert len(rest["conversations"]) == 1
    assert rest["next_before"] is None
    bad = await client.get("/v1/conversations?before=yesterday")
    assert bad.status_code == 422
