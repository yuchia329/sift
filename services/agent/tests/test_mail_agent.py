"""The mail tools wired into the agent: runner options, status labels, turns, /v1/status."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from claude_agent_sdk.types import StreamEvent

from sift_agent.actions import ACTION_TOOLS
from sift_agent.app import create_app
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import Address, MailItem
from sift_agent.mail.tools import ALLOWED_TOOLS, MailToolkitSource, MailTools
from sift_agent.prompting import NO_TOOLS, ClientContext
from sift_agent.runner.claude import ClaudeRunner, deny_unlisted_tools
from sift_agent.runner.fake import FakeRunner
from sift_agent.runner.mapping import TurnMapper
from sift_agent.store import Store
from sift_agent.toolkit import NO_MAIL, TurnToolkit
from sift_agent.turns import TurnManager

from .conftest import AUTH, make_settings, new_id
from .test_claude_mapping import RecordingSink, request


def seed_index(path: Path) -> MailIndex:
    index = MailIndex.open(path)
    index.ensure_account("gmail", "gmail", "Gmail")
    index.upsert(
        "gmail",
        [
            MailItem(
                provider_id="1",
                date=datetime(2025, 3, 1, tzinfo=UTC),
                subject="Lease renewal",
                sender=Address("Leasing Office", "leasing@apts.com"),
                body="Your lease renews on June 1.",
            )
        ],
    )
    return index


@pytest.fixture
def toolkit(tmp_path: Path) -> MailTools:
    seed_index(tmp_path / "index.db")
    reader = MailIndex.open_readonly(tmp_path / "index.db")
    assert reader is not None
    return MailTools(reader)


# ----- runner options -----


def test_options_allow_exactly_the_mail_tools(tmp_path: Path, toolkit: MailTools) -> None:
    settings = make_settings(tmp_path, runner="claude")
    options = ClaudeRunner(settings).build_options(
        request(toolkit=toolkit, client_tz="Europe/Paris"), print
    )
    assert options.tools == []  # still no built-in tools
    assert options.allowed_tools == list(ALLOWED_TOOLS)
    assert list(options.mcp_servers) == ["sift"]  # type: ignore[arg-type]
    assert options.permission_mode == "dontAsk"
    assert options.strict_mcp_config is True


@pytest.mark.anyio
async def test_deny_hook_with_the_mail_allowlist() -> None:
    hook = deny_unlisted_tools(ALLOWED_TOOLS)
    assert await hook({"tool_name": "mcp__sift__search_email"}, "t1", None) == {}
    for name in ("Bash", "Read", "WebFetch", "mcp__sift__send_email", "mcp__sift__search_email2"):
        denied = await hook({"tool_name": name}, "t2", None)
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny", name


# ----- status labels from the streamed tool input -----


def test_tool_status_shows_what_is_being_searched(toolkit: MailTools) -> None:
    sink = RecordingSink()
    mapper = TurnMapper(sink, describe_tool=toolkit.describe)  # type: ignore[arg-type]
    events: list[dict[str, Any]] = [
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "name": "mcp__sift__search_email"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "le'},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": 'ase"}'},
        },
        {"type": "content_block_stop", "index": 1},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "name": "mcp__sift__get_email"},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": "{not json"},
        },
        {"type": "content_block_stop", "index": 2},
    ]
    for event in events:
        mapper.feed(StreamEvent(uuid="u", session_id="s", event=event, parent_tool_use_id=None))
    assert sink.kinds("status") == [
        ("tool", "Searching email"),
        ("tool", "Searching email for “lease”"),
        ("tool", "Reading an email"),
        ("tool", "Reading an email"),
    ]


# ----- turns -----


@pytest.fixture
async def make_manager(
    tmp_path: Path, store: Store
) -> AsyncIterator[Callable[..., tuple[TurnManager, FakeRunner]]]:
    managers: list[TurnManager] = []

    def factory(source: Any, **settings: Any) -> tuple[TurnManager, FakeRunner]:
        runner = FakeRunner(words_per_second=5000)
        manager = TurnManager(
            store=store,
            runner=runner,
            settings=make_settings(tmp_path, **settings),
            toolkit_source=source,
        )
        manager.start()
        managers.append(manager)
        return manager, runner

    yield factory
    for manager in managers:
        await manager.shutdown(grace=1)


async def run_turn(manager: TurnManager, text: str) -> list[Any]:
    records, _ = await manager.start_turn(
        conversation_id=new_id(),
        text=text,
        client_message_id=new_id(),
        context=ClientContext(tz="America/Los_Angeles"),
    )
    turn = manager.get_turn(records.turn_id)
    assert turn is not None
    return [event async for event in turn.subscribe(0)]


@pytest.mark.anyio
async def test_a_turn_gets_the_toolkit_prompt_and_time_zone(
    make_manager: Callable[..., tuple[TurnManager, FakeRunner]], toolkit: MailTools
) -> None:
    manager, runner = make_manager(lambda: toolkit)
    events = await run_turn(manager, "!mail lease")
    statuses = [
        e.data["detail"] for e in events if e.type == "status" and e.data["phase"] == "tool"
    ]
    assert statuses == ["Searching email", "Searching email for “lease”"]
    done = events[-1]
    assert done.type == "done" and "Lease renewal" in done.data["text"]
    sent = runner.requests[-1]
    assert isinstance(sent.toolkit, TurnToolkit) and sent.toolkit.mail is toolkit
    assert sent.toolkit.allowed_tools == (*ALLOWED_TOOLS, *ACTION_TOOLS)
    assert sent.client_tz == "America/Los_Angeles"
    assert "Connected mailboxes: Gmail." in sent.system_prompt
    assert "propose_event" in sent.system_prompt
    assert NO_TOOLS not in sent.system_prompt and NO_MAIL not in sent.system_prompt


@pytest.mark.anyio
async def test_without_a_mail_index_the_agent_is_told_it_has_no_mail(
    make_manager: Callable[..., tuple[TurnManager, FakeRunner]],
) -> None:
    def broken() -> None:
        raise RuntimeError("index unreadable")

    for source in (lambda: None, broken):
        manager, runner = make_manager(source)
        events = await run_turn(manager, "!mail lease")
        assert events[-1].type == "done"
        assert "No mail index yet" in events[-1].data["text"]
        sent = runner.requests[-1]
        assert sent.toolkit is not None and sent.toolkit.allowed_tools == ACTION_TOOLS
        assert NO_MAIL in sent.system_prompt


@pytest.mark.anyio
async def test_with_actions_off_and_no_mail_the_agent_has_no_tools(
    make_manager: Callable[..., tuple[TurnManager, FakeRunner]],
) -> None:
    manager, runner = make_manager(lambda: None, actions="off")
    events = await run_turn(manager, "!event Lunch")
    assert "switched off" in events[-1].data["text"]
    assert runner.requests[-1].toolkit is None
    assert NO_TOOLS in runner.requests[-1].system_prompt


# ----- /v1/status -----


async def status(settings: Any) -> dict[str, Any]:
    app = create_app(settings, runner=FakeRunner(words_per_second=5000))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as http:
            response = await http.get("/v1/status")
            assert response.status_code == 200
            return response.json()


@pytest.mark.anyio
async def test_status_reports_connected_mailboxes(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    assert (await status(settings))["mail"] == {"enabled": False, "accounts": []}
    seed_index(settings.index_path).record_sync("gmail", error=None)
    mail = (await status(settings))["mail"]
    assert mail["enabled"] is True
    account = mail["accounts"][0]
    assert account["id"] == "gmail" and account["messages"] == 1
    assert account["oldest"] == "2025-03-01T00:00:00.000Z"
    assert account["last_success_at"].endswith("Z") and account["last_error"] is None
    assert (await status(make_settings(tmp_path, mail="off")))["mail"] is None


def test_toolkit_source_is_rechecked_without_a_restart(tmp_path: Path) -> None:
    clock = [0.0]
    source = MailToolkitSource(tmp_path / "index.db", clock=lambda: clock[0])
    assert source() is None
    seed_index(tmp_path / "index.db")
    clock[0] = 60.0
    assert isinstance(source(), MailTools)
    asyncio.run(asyncio.sleep(0))


@pytest.mark.anyio
async def test_a_turn_gets_the_chat_tools_once_a_chat_is_imported(
    tmp_path: Path, store: Store
) -> None:
    from sift_agent.chats import demo
    from sift_agent.chats.tools import ALLOWED_TOOLS as CHAT_TOOLS
    from sift_agent.chats.tools import ChatToolkitSource

    demo.load_demo(tmp_path / "chats.db")
    runner = FakeRunner(words_per_second=5000)
    manager = TurnManager(
        store=store,
        runner=runner,
        settings=make_settings(tmp_path),
        toolkit_source=lambda: None,
        chat_source=ChatToolkitSource(tmp_path / "chats.db"),
    )
    manager.start()
    try:
        events = await run_turn(manager, "!chats dinner")
    finally:
        await manager.shutdown(grace=1)

    assert events[-1].type == "done"
    assert "«dinner»" in events[-1].data["text"]
    assert any(e.type == "status" and "Searching chats" in str(e.data) for e in events)
    sent = runner.requests[-1]
    assert sent.toolkit is not None and set(CHAT_TOOLS) <= set(sent.toolkit.allowed_tools)
    assert "WhatsApp (2 chats), LINE (1 chat)" in sent.system_prompt
    assert "cannot read email" in sent.system_prompt
