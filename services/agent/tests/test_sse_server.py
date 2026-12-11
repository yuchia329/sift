"""SSE over a real uvicorn socket: incremental delivery, disconnects, replay and pings."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path

import fastapi.routing
import httpx
import pytest
import uvicorn

from sift_agent.app import create_app
from sift_agent.runner.fake import FakeRunner

from .conftest import AUTH, make_settings, new_id, parse_sse, turn_body

pytestmark = pytest.mark.anyio


@pytest.fixture
async def base_url(tmp_path: Path) -> AsyncIterator[str]:
    app = create_app(make_settings(tmp_path), runner=FakeRunner(words_per_second=2000))
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await asyncio.wait_for(task, timeout=20)


async def read_events(response: httpx.Response, until: int | None = None):
    """Collect (arrival_time, raw_block) pairs from a live stream."""
    received: list[tuple[float, str]] = []
    buffer = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            received.append((time.monotonic(), block))
            if until is not None and len(received) >= until:
                return received
    return received


async def test_deltas_arrive_incrementally(base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, headers=AUTH, timeout=30) as http:
        cid = new_id()
        started = await http.post(f"/v1/conversations/{cid}/turns", json=turn_body("!slow 1.5"))
        turn_id = started.json()["turn_id"]
        async with http.stream("GET", f"/v1/turns/{turn_id}/events") as response:
            assert response.headers["cache-control"] == "no-cache"
            received = await read_events(response)
        delta_times = [t for t, block in received if "event: delta" in block]
        assert len(delta_times) >= 5
        assert delta_times[-1] - delta_times[0] > 0.8  # spread out, not one burst
        assert "event: done" in received[-1][1]


async def test_disconnect_does_not_stop_the_turn_and_replay_resumes(base_url: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, headers=AUTH, timeout=30) as http:
        cid = new_id()
        started = await http.post(f"/v1/conversations/{cid}/turns", json=turn_body("!slow 1"))
        turn_id = started.json()["turn_id"]
        async with http.stream("GET", f"/v1/turns/{turn_id}/events") as response:
            first = await read_events(response, until=3)  # meta, status, first delta
        seen = parse_sse("\n\n".join(block for _, block in first)).events
        last_seq = seen[-1].id

        for _ in range(100):  # the turn keeps going with nobody listening
            detail = (await http.get(f"/v1/conversations/{cid}")).json()
            if detail["active_turn"] is None:
                break
            await asyncio.sleep(0.1)
        assert detail["messages"][-1]["status"] == "complete"

        rest = parse_sse((await http.get(f"/v1/turns/{turn_id}/events?after={last_seq}")).text)
        assert rest.events[0].id == last_seq + 1
        assert rest.events[-1].event == "done"
        streamed = "".join(e.data["text"] for e in seen + rest.events if e.event == "delta")
        assert streamed == rest.events[-1].data["text"]


async def test_keepalive_pings_during_silence(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.2)
    async with httpx.AsyncClient(base_url=base_url, headers=AUTH, timeout=30) as http:
        started = await http.post(f"/v1/conversations/{new_id()}/turns", json=turn_body("!think 1"))
        async with http.stream("GET", f"/v1/turns/{started.json()['turn_id']}/events") as response:
            received = await read_events(response)
        assert any(block.strip() == ": ping" for _, block in received)
