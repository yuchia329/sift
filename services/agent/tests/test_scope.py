"""Limiting a message to some places (scope.py): the place list, the tools that refuse the
others, the <context> line, the `searched` events and the API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from sift_agent.app import create_app
from sift_agent.chats.demo import load_demo
from sift_agent.chats.index import ChatIndex
from sift_agent.chats.tools import ChatTools
from sift_agent.config import Settings
from sift_agent.mail.index import MailIndex
from sift_agent.mail.model import Address, MailItem
from sift_agent.mail.tools import MailTools
from sift_agent.media.index import MediaIndex, MediaRef
from sift_agent.media.library import MediaLibrary
from sift_agent.media.objects import LocalObjectStore
from sift_agent.media.tools import MediaTools
from sift_agent.runner.base import RunOutcome, RunRequest, RunSink
from sift_agent.runner.fake import FakeRunner
from sift_agent.scope import EVERYWHERE, Scope, TurnScope, context_line, list_places
from sift_agent.toolkit import SCOPE_NOTE, TurnToolkit

from .conftest import AUTH, make_settings, new_id, parse_sse, turn_body
from .test_media_show import jpeg

T0 = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
TZ = "America/Los_Angeles"


def mailbox(path: Path) -> MailIndex:
    """Two mailboxes, each with one email about the lease."""
    index = MailIndex.open(path)
    for account, name, sender in (
        ("gmail", "Gmail", "landlord@rent.example"),
        ("outlook", "Outlook", "agent@homes.example"),
    ):
        index.ensure_account(account, account, name)
        index.upsert(
            account,
            [
                MailItem(
                    provider_id=f"{account}-1",
                    date=T0,
                    subject=f"Lease renewal ({name})",
                    sender=Address(name=f"{name} Sender", email=sender),
                    body="Please sign the lease renewal by Friday.",
                )
            ],
        )
    return index


def chats(path: Path) -> ChatIndex:
    load_demo(path)  # two WhatsApp chats and one LINE chat
    index = ChatIndex.open_readonly(path)
    assert index is not None
    return index


def gmail_id(index: MailIndex, account: str) -> str:
    return f"e{index.get_by_key(account, f'{account}-1').hit.id}"  # type: ignore[union-attr]


# ----- the scope itself -----


def test_a_scope_is_read_from_place_ids() -> None:
    scope = Scope.of(["mail:gmail", "chat:line", "chat:line"])
    assert scope.limited and scope.place_ids == ["mail:gmail", "chat:line"]
    assert scope.mailbox_ok("gmail") and not scope.mailbox_ok("outlook")
    assert scope.app_ok("line") and not scope.app_ok("whatsapp")
    only_chats = Scope.of(["chat:line"])
    assert only_chats.no_mail and not only_chats.no_chats
    assert Scope.of(None) is EVERYWHERE and not EVERYWHERE.limited
    assert EVERYWHERE.mailbox_ok("anything") and EVERYWHERE.mail_accounts() is None
    with pytest.raises(ValueError):
        Scope.of(["files:photos"])


def test_places_list_mailboxes_then_chat_apps(tmp_path: Path) -> None:
    mail = MailTools(mailbox(tmp_path / "index.db"))
    chat = ChatTools(chats(tmp_path / "chats.db"))
    places = list_places(mail, chat)
    assert [(p.id, p.name, p.items) for p in places] == [
        ("mail:gmail", "Gmail", 1),
        ("mail:outlook", "Outlook", 1),
        ("chat:whatsapp", "WhatsApp", 20),
        ("chat:line", "LINE", 7),
    ]
    assert places[2].detail == "2 chats" and places[3].detail == "1 chat"
    light = list_places(mail, chat, counts=False)
    assert [p.id for p in light] == [p.id for p in places] and light[0].items == 0
    known = {p.id: p for p in places}
    line = context_line(Scope.of(["mail:gmail", "chat:line"]), known)
    assert line == "search_only: Gmail (mailbox), LINE (chat app)"
    assert context_line(EVERYWHERE, known) is None


# ----- the tools refuse other places -----


@pytest.mark.anyio
async def test_mail_tools_search_and_read_only_the_mailboxes_in_scope(tmp_path: Path) -> None:
    index = mailbox(tmp_path / "index.db")
    tools = MailTools(index)
    known = {p.id: p for p in list_places(tools, None)}
    searched: list[list[str]] = []
    scope = TurnScope(Scope.of(["mail:gmail"]), known, lambda ids: searched.append(list(ids)))

    found = await tools.call("search_email", {"query": "lease"}, TZ, scope=scope)
    assert "Lease renewal (Gmail)" in found and "Outlook" not in found
    everywhere = await tools.call("search_email", {"query": "lease"}, TZ)
    assert "(Gmail)" in everywhere and "(Outlook)" in everywhere

    refused = await tools.call(
        "search_email", {"query": "lease", "account": "outlook"}, TZ, scope=scope
    )
    assert "limited this message to Gmail" in refused and "mailbox Outlook" in refused
    count = await tools.call("count_emails", {"query": "lease"}, TZ, scope=scope)
    assert count.startswith("1 email match")
    people = await tools.call("find_people", {"query": "sender"}, TZ, scope=scope)
    assert "Gmail Sender" in people and "Outlook Sender" not in people
    other = await tools.call("get_email", {"id": gmail_id(index, "outlook")}, TZ, scope=scope)
    assert "limited this message to Gmail" in other and "Please sign" not in other
    own = await tools.call("get_email", {"id": gmail_id(index, "gmail")}, TZ, scope=scope)
    assert "Please sign" in own
    listed = await tools.call("mail_accounts", {}, TZ, scope=scope)
    assert "outlook (Outlook): 1 emails" in listed and "not searched for this message" in listed
    assert searched == [["mail:gmail"]] * 3  # search, count, people; not the refusal or reads

    no_mail = TurnScope(Scope.of(["chat:line"]), known)
    assert "cannot be searched" in await tools.call(
        "search_email", {"query": "lease"}, TZ, scope=no_mail
    )
    index.close()


@pytest.mark.anyio
async def test_chat_tools_search_and_read_only_the_apps_in_scope(tmp_path: Path) -> None:
    index = chats(tmp_path / "chats.db")
    tools = ChatTools(index)
    known = {p.id: p for p in list_places(None, tools)}
    searched: list[list[str]] = []
    scope = TurnScope(Scope.of(["chat:line"]), known, lambda ids: searched.append(list(ids)))

    assert "Juniper St" in await tools.call("search_chats", {"query": "lantern"}, TZ)
    hidden = await tools.call("search_chats", {"query": "lantern"}, TZ, scope=scope)
    assert "No conversations match" in hidden
    line = await tools.call("search_chats", {"query": "餐廳"}, TZ, scope=scope)
    assert 'app="LINE"' in line
    refused = await tools.call(
        "search_chats", {"query": "lantern", "app": "whatsapp"}, TZ, scope=scope
    )
    assert "limited this message to LINE" in refused and "WhatsApp chats" in refused
    count = await tools.call("count_chat_messages", {"group_by": "chat"}, TZ, scope=scope)
    assert "Book Club" not in count and "7 messages match" in count
    listed = await tools.call("list_chats", {}, TZ, scope=scope)
    assert "line-mom" in listed and "whatsapp" not in listed.split("Imported chats")[1]
    assert "Not listed: the WhatsApp chats" in listed
    whatsapp = (await tools.call("search_chats", {"query": "lantern"}, TZ)).split('"')[1]
    read = await tools.call("read_chat", {"id": whatsapp}, TZ, scope=scope)
    assert "limited this message to LINE" in read and "Juniper" not in read
    assert searched == [["chat:line"]] * 3  # two searches and the count

    by_name = TurnScope(EVERYWHERE, known, lambda ids: searched.append(list(ids)))
    await tools.call("search_chats", {"query": "pick", "chat": "book"}, TZ, scope=by_name)
    assert searched[-1] == ["chat:whatsapp"]
    no_chats = TurnScope(Scope.of(["mail:gmail"]), known)
    assert "cannot be searched" in await tools.call("list_chats", {}, TZ, scope=no_chats)
    index.close()


@pytest.mark.anyio
async def test_media_tools_keep_to_the_files_of_places_in_scope(tmp_path: Path) -> None:
    library = MediaLibrary(
        MediaIndex.open(tmp_path / "media.db"),
        previews=tmp_path / "media" / "previews",
        large=tmp_path / "media" / "large",
        objects=LocalObjectStore(tmp_path / "objects"),
    )
    common: dict[str, Any] = {"date": T0, "sender": "Mei", "title": "Lease"}
    in_mail = library.add(
        jpeg(color="red"),
        MediaRef(source="mail", owner="gmail", ref="g1", part="0", name="lease.jpg", **common),
        mime="image/jpeg",
    )
    in_chat = library.add(
        jpeg(color="blue"),
        MediaRef(source="chat", owner="whatsapp-sam-rivera", ref="w1", name="lease2.jpg", **common),
        mime="image/jpeg",
    )
    tools = MediaTools(library.index, library.previews, library.large)
    mail_only = TurnScope(Scope.of(["mail:gmail"]))

    async def run(name: str, args: dict[str, Any], scope: TurnScope, chats: Any = None) -> str:
        result = await tools.call(name, args, TZ, scope=scope, chats_in_scope=chats)
        return "\n".join(p.get("text", "") for p in result["content"] if p["type"] == "text")

    found = await run("search_media", {"query": "lease"}, mail_only)
    assert f"m{in_mail.media_id}" in found and f"m{in_chat.media_id}" not in found
    line_only = TurnScope(Scope.of(["chat:line"]))
    assert "1 file" not in await run("search_media", {"query": "lease"}, line_only, frozenset())
    sam = TurnScope(Scope.of(["chat:whatsapp"]))
    only_sam = await run(
        "search_media", {"query": "lease"}, sam, frozenset({"whatsapp-sam-rivera"})
    )
    assert f"m{in_chat.media_id}" in only_sam and f"m{in_mail.media_id}" not in only_sam
    refused = await run("search_media", {"query": "lease", "source": "chat"}, mail_only)
    assert "files sent in chats" in refused
    view = await run("view_media", {"id": f"m{in_chat.media_id}"}, mail_only)
    assert "this file cannot be searched" in view
    show = await run(
        "show_media", {"ids": [f"m{in_mail.media_id}", f"m{in_chat.media_id}"]}, mail_only
    )
    assert "some of these files" in show
    library.index.close()


def test_the_system_prompt_explains_search_only_whenever_there_are_tools(tmp_path: Path) -> None:
    mail = MailTools(mailbox(tmp_path / "index.db"))
    assert SCOPE_NOTE in TurnToolkit(mail, None).prompt_section()
    assert SCOPE_NOTE not in TurnToolkit(None, None).prompt_section()
    limited = TurnToolkit(
        mail, None, scope=Scope.of(["mail:outlook"]), places=list_places(mail, None)
    )
    assert limited.context_line() == "search_only: Outlook (mailbox)"
    assert TurnToolkit(mail, None).context_line() is None


# ----- the API -----


class RecordingRunner(FakeRunner):
    def __init__(self) -> None:
        super().__init__(words_per_second=5000)
        self.prompts: list[str] = []

    async def run(self, req: RunRequest, sink: RunSink, cancel: asyncio.Event) -> RunOutcome:
        self.prompts.append(req.prompt)
        return await super().run(req, sink, cancel)


@pytest.fixture
def places_settings(tmp_path: Path) -> Settings:
    settings = make_settings(tmp_path)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    mailbox(settings.index_path).close()
    chats(settings.chat_index_path).close()
    return settings


@pytest.fixture
async def recording() -> RecordingRunner:
    return RecordingRunner()


@pytest.fixture
async def places_client(
    places_settings: Settings, recording: RecordingRunner
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(places_settings, runner=recording)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://sift.test", headers=AUTH
        ) as http:
            yield http


async def run(client: httpx.AsyncClient, cid: str, text: str, **body: Any) -> list[Any]:
    started = await client.post(f"/v1/conversations/{cid}/turns", json=turn_body(text, **body))
    assert started.status_code == 202, started.text
    stream = await client.get(f"/v1/turns/{started.json()['turn_id']}/events")
    return parse_sse(stream.text).events


@pytest.mark.anyio
async def test_places_lists_what_a_message_can_be_limited_to(
    places_client: httpx.AsyncClient,
) -> None:
    response = await places_client.get("/v1/places")
    assert response.status_code == 200
    assert response.json()["places"][0] == {
        "id": "mail:gmail",
        "kind": "mail",
        "name": "Gmail",
        "detail": None,
        "items": 1,
    }
    assert [p["id"] for p in response.json()["places"]] == [
        "mail:gmail",
        "mail:outlook",
        "chat:whatsapp",
        "chat:line",
    ]
    assert (await places_client.get("/v1/places", headers={"Authorization": ""})).status_code == 401


@pytest.mark.anyio
async def test_a_message_limited_to_places_searches_only_there_and_says_where(
    places_client: httpx.AsyncClient, recording: RecordingRunner
) -> None:
    cid = new_id()
    events = await run(places_client, cid, "!mail lease", scope={"places": ["mail:outlook"]})
    assert "search_only: Outlook (mailbox)\n</context>" in recording.prompts[-1]
    searched = [e.data for e in events if e.event == "searched"]
    assert searched == [
        {"places": [{"id": "mail:outlook", "kind": "mail", "name": "Outlook", "searches": 1}]}
    ]
    reply = events[-1].data["text"]
    assert "(Outlook)" in reply and "(Gmail)" not in reply

    refused = await run(places_client, cid, "!chats lantern", scope={"places": ["mail:outlook"]})
    assert "limited this message to Outlook" in refused[-1].data["text"]
    assert not [e for e in refused if e.event == "searched"]

    everywhere = await run(places_client, cid, "!chats lantern")
    assert "search_only" not in recording.prompts[-1]
    last = [e.data for e in everywhere if e.event == "searched"][-1]["places"]
    assert [(p["id"], p["searches"]) for p in last] == [("chat:whatsapp", 1), ("chat:line", 1)]

    messages = (await places_client.get(f"/v1/conversations/{cid}")).json()["messages"]
    assert messages[0]["scope"] == [{"id": "mail:outlook", "kind": "mail", "name": "Outlook"}]
    assert messages[1]["searched"] == searched[0]["places"]
    assert messages[4]["scope"] == [] and messages[5]["searched"] == last


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("scope", "message"),
    [
        ({"places": []}, None),
        ({"places": ["mail:Gmail"]}, None),
        ({"places": ["files:photos"]}, None),
        ({"places": ["mail:icloud"]}, "None of these places"),
    ],
)
async def test_a_scope_must_name_places_that_exist(
    places_client: httpx.AsyncClient, scope: dict[str, Any], message: str | None
) -> None:
    response = await places_client.post(
        f"/v1/conversations/{new_id()}/turns", json=turn_body("hi", scope=scope)
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    if message:
        assert message in response.json()["error"]["message"]


@pytest.mark.anyio
async def test_unknown_places_are_dropped_when_others_exist(
    places_client: httpx.AsyncClient, recording: RecordingRunner
) -> None:
    await run(places_client, new_id(), "hi", scope={"places": ["mail:icloud", "chat:line"]})
    assert "search_only: LINE (chat app)" in recording.prompts[-1]
