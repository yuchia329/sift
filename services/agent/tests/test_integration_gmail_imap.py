"""Gmail over IMAP: connect and sync against the iCloud tests' fake IMAP server, with Gmail's
All Mail folder and X-GM-LABELS. No network."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from sift_agent.config import SyncSettings
from sift_agent.integrations import ConnectorContext, gmail_imap, icloud, provider_module
from sift_agent.integrations.base import AuthExpired, ConnectIO, SyncError
from sift_agent.integrations.secrets import SecretStore, generate_key, parse_key
from sift_agent.mail.index import MailHit, MailIndex, MailQuery
from sift_agent.sync import IndexWriter

from .test_integration_icloud import FakeServer, FakeSession, mail

ADDRESS = "Me@Gmail.com"
PASSWORD = "abcdefghijklmnop"
ALL_MAIL = "[Gmail]/All Mail"


class GmailServer(FakeServer):
    """The fake IMAP server with Gmail's labels and thread ids on each message."""

    def __init__(self) -> None:
        super().__init__()
        self.username = ADDRESS
        self.password = PASSWORD
        self.labels: dict[int, tuple[str, ...]] = {}
        self.threads: dict[int, str] = {}
        self.tabs: dict[int, str] = {}  # Gmail's tab ("primary", "promotions", ...) by UID

    def add(
        self,
        raw: bytes,
        *labels: str,
        flags: Sequence[str] = (),
        thread: str = "",
        tab: str = "",
    ) -> int:
        uid = self.folders[ALL_MAIL].add(raw, *flags)
        self.labels[uid] = labels
        if thread:
            self.threads[uid] = thread
        if tab:
            self.tabs[uid] = tab
        return uid

    async def open(self, host: str, port: int) -> FakeSession:
        session = GmailSession(self, host, port)
        self.sessions.append(session)
        return session


class GmailSession(FakeSession):
    server: GmailServer

    async def uid_search(self, criteria: str) -> list[int]:
        match = re.fullmatch(r'(.*) X-GM-RAW "category:(\w+)"', criteria)
        if match is None:
            return await super().uid_search(criteria)
        found = await super().uid_search(match.group(1))
        return [uid for uid in found if self.server.tabs.get(uid) == match.group(2)]

    async def uid_fetch(self, uids: Sequence[int]) -> list[icloud.FetchedMessage]:
        found = await super().uid_fetch(uids)
        if self.selected_name != ALL_MAIL:
            return found
        return [
            m._replace(
                labels=self.server.labels.get(m.uid, ()), thread_id=self.server.threads.get(m.uid)
            )
            for m in found
        ]


@pytest.fixture
def settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(data_dir=tmp_path, secrets_key=generate_key(), mail_backfill_days=365)


@pytest.fixture
def store(settings: SyncSettings) -> SecretStore:
    assert settings.secrets_key is not None
    return SecretStore(
        settings.credentials_path, parse_key(settings.secrets_key.get_secret_value())
    )


@pytest.fixture
def server() -> GmailServer:
    server = GmailServer()
    server.folder("INBOX")
    server.folder("[Gmail]", "\\Noselect", "\\HasChildren")
    server.folder(ALL_MAIL, "\\All", "\\HasNoChildren")
    server.folder("[Gmail]/Sent Mail", "\\Sent")
    server.folder("[Gmail]/Spam", "\\Junk")
    server.folder("Receipts")
    return server


@pytest.fixture
def index(settings: SyncSettings) -> Iterator[MailIndex]:
    index = MailIndex.open(settings.index_path)
    index.ensure_account("gmail-imap", "imap", "Gmail")
    yield index
    index.close()


def run_connect(
    settings: SyncSettings, store: SecretStore, server: GmailServer, io: ConnectIO
) -> str:
    async def go() -> str:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            return await gmail_imap.connect(ctx, io, session_factory=server.open)

    return asyncio.run(go())


def connect(settings: SyncSettings, store: SecretStore, server: GmailServer) -> None:
    io = ConnectIO(
        say=lambda _: None, ask=lambda _: ADDRESS, ask_secret=lambda _: "abcd efgh ijkl mnop"
    )
    run_connect(settings, store, server, io)
    server.commands.clear()
    server.sessions.clear()


def run_sync(
    index: MailIndex, settings: SyncSettings, store: SecretStore, server: GmailServer
) -> None:
    writer = IndexWriter(
        index, "gmail-imap", deadline=float("inf"), body_max_chars=20_000, clock=lambda: 0.0
    )

    async def go() -> None:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            connector = gmail_imap.build(ctx, session_factory=server.open)
            await connector.sync(writer, index.get_state("gmail-imap"))

    asyncio.run(go())


def hits(index: MailIndex) -> list[MailHit]:
    return index.search(MailQuery(account="gmail-imap"), sort="oldest", limit=50).hits


# ----- connect -----


def test_connect_signs_in_with_the_address_and_stores_the_app_password(
    settings: SyncSettings,
    store: SecretStore,
    server: GmailServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    said: list[str] = []
    io = ConnectIO(
        say=said.append, ask=lambda _: f" {ADDRESS} ", ask_secret=lambda _: "abcd efgh ijkl mnop"
    )

    assert run_connect(settings, store, server, io) == "me@gmail.com"

    assert store.get("account:gmail-imap") == {
        "integration": "gmail-imap",
        "username": ADDRESS,
        "password": PASSWORD,
        "host": "imap.gmail.com",
        "port": 993,
        "address": "me@gmail.com",
    }
    [session] = server.sessions
    assert session.address == ("imap.gmail.com", 993)
    assert server.commands == [f"LOGIN {ADDRESS}", "SELECT INBOX", "LIST"]
    assert session.logged_out
    shown = "\n".join(said)
    assert "myaccount.google.com/apppasswords" in shown
    assert "2-Step Verification" in shown
    assert PASSWORD not in shown + caplog.text


def test_connect_under_a_name_keeps_it_apart(
    settings: SyncSettings, store: SecretStore, server: GmailServer
) -> None:
    io = ConnectIO(say=lambda _: None, ask=lambda _: ADDRESS, ask_secret=lambda _: PASSWORD)

    async def go() -> None:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            await gmail_imap.connect(ctx, io, account="work", session_factory=server.open)
            connector = gmail_imap.build(ctx, account="work", session_factory=server.open)
            assert (connector.account_id, connector.display_name) == ("work", "Gmail (work)")

    asyncio.run(go())
    assert store.get("account:gmail-imap") is None
    assert (store.get("account:work") or {})["integration"] == "gmail-imap"


def test_connect_with_a_rejected_password_stores_nothing(
    settings: SyncSettings, store: SecretStore, server: GmailServer
) -> None:
    server.password = "another-password"
    io = ConnectIO(say=lambda _: None, ask=lambda _: ADDRESS, ask_secret=lambda _: PASSWORD)

    with pytest.raises(AuthExpired, match="2-Step Verification"):
        run_connect(settings, store, server, io)
    assert store.get("account:gmail-imap") is None


def test_connect_says_how_to_show_all_mail_when_it_is_hidden(
    settings: SyncSettings, store: SecretStore, server: GmailServer
) -> None:
    del server.folders[ALL_MAIL]
    io = ConnectIO(say=lambda _: None, ask=lambda _: ADDRESS, ask_secret=lambda _: PASSWORD)

    with pytest.raises(SyncError, match='"Show in IMAP" for All Mail'):
        run_connect(settings, store, server, io)
    assert store.get("account:gmail-imap") is None
    assert server.sessions[0].logged_out


# ----- sync -----


def test_sync_reads_all_mail_only_and_takes_the_place_from_the_labels(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    server.add(mail("Lease renewal"), "\\Inbox", "\\Important", "Home", thread="1798")
    server.add(mail("Re: Lease renewal", sender="Me <me@gmail.com>"), "\\Sent", flags=["\\Seen"])
    server.add(mail("Old receipt"), "Receipts", flags=["\\Seen"])
    server.add(mail("Half-written reply"), "\\Draft", flags=["\\Draft"])
    server.folders["Receipts"].add(mail("Old receipt"))  # the same email again, as a label view
    server.folders["[Gmail]/Spam"].add(mail("You won"))

    run_sync(index, settings, store, server)

    assert all(name == ALL_MAIL for name, _ in server.fetched)
    found = {hit.subject: hit for hit in hits(index)}
    assert set(found) == {"Lease renewal", "Re: Lease renewal", "Old receipt"}
    inbox, sent, archived = found["Lease renewal"], found["Re: Lease renewal"], found["Old receipt"]
    assert (inbox.folder, inbox.from_me, inbox.thread_id) == ("Inbox", False, "1798")
    assert set(inbox.labels) >= {"Inbox", "Important", "Home"}
    assert (sent.folder, sent.from_me) == ("Sent", True)
    assert archived.folder == "Archive"
    stored_inbox = index.get(inbox.id)
    stored_archived = index.get(archived.id)
    assert stored_inbox is not None and stored_inbox.unread is True
    assert stored_archived is not None and stored_archived.unread is False
    assert index.overview()[0].address == "me@gmail.com"


def test_new_mail_and_deletions_follow_all_mail(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    first = server.add(mail("First"), "\\Inbox")
    run_sync(index, settings, store, server)
    server.add(mail("Second"), "\\Inbox")
    del server.folders[ALL_MAIL].messages[first]

    run_sync(index, settings, store, server)

    assert [hit.subject for hit in hits(index)] == ["Second"]


def test_a_revoked_app_password_says_how_to_reconnect(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    server.password = "revoked"

    with pytest.raises(AuthExpired) as raised:
        run_sync(index, settings, store, server)
    assert str(raised.value) == (
        "Gmail rejected the app password: create a new one. Run `make connect-gmail-imap` again."
    )


def test_all_mail_hidden_later_fails_the_sync_with_the_fix(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    del server.folders[ALL_MAIL]

    with pytest.raises(SyncError, match="Show in IMAP"):
        run_sync(index, settings, store, server)


# ----- pieces -----


def test_the_integration_name_finds_its_module() -> None:
    assert provider_module("gmail-imap") is gmail_imap


def test_gmail_sessions_ask_for_labels_and_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake_open(host: str, port: int, *, fetch_items: str = "") -> Any:
        calls.append((host, port, fetch_items))
        return None

    monkeypatch.setattr(icloud, "open_imap_session", fake_open)
    asyncio.run(gmail_imap.GMAIL.open_session("imap.gmail.com", 993))
    asyncio.run(icloud.ICLOUD.open_session("imap.mail.me.com", 993))

    assert calls[0][2] == gmail_imap.FETCH_ITEMS
    assert "X-GM-LABELS X-GM-THRID" in calls[0][2]
    assert calls[1] == ("imap.mail.me.com", 993, "")  # iCloud: the default items


def test_parse_fetch_response_reads_gmail_labels_and_thread() -> None:
    data = [
        (
            b'1 (X-GM-THRID 1278455344230334865 X-GM-LABELS (\\Inbox "Caf&AOk-" Work) UID 7'
            b" FLAGS (\\Seen) BODY[]<0> {5}",
            b"hello",
        ),
        b")",
    ]
    [message] = icloud.parse_fetch_response(data)

    assert message.uid == 7
    assert message.thread_id == "1278455344230334865"
    assert message.labels == ("\\Inbox", "Caf&AOk-", "Work")
    assert [gmail_imap.label_name(label) for label in message.labels] == ["Inbox", "Café", "Work"]


# ----- categories -----


def test_gmail_tabs_set_the_category_and_headers_fill_in_the_rest(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    server.add(mail("Lunch Friday?"), "\\Inbox", tab="primary")
    server.add(mail("Spring sale"), "\\Inbox", tab="promotions")
    server.add(mail("Your receipt"), "\\Inbox", tab="updates")
    server.add(mail("No tab here"), "\\Inbox")

    run_sync(index, settings, store, server)

    found = {hit.subject: hit.category for hit in hits(index)}
    assert found == {
        "Lunch Friday?": "personal",
        "Spring sale": "promotions",
        "Your receipt": "updates",
        "No tab here": "personal",  # no Gmail tab: classified from its (personal) headers
    }


def test_mail_indexed_before_categories_gets_them_once(
    settings: SyncSettings, store: SecretStore, server: GmailServer, index: MailIndex
) -> None:
    connect(settings, store, server)
    uid = server.add(mail("Flash deal"), "\\Inbox")
    run_sync(index, settings, store, server)
    assert [hit.category for hit in hits(index)] == ["personal"]
    with index._write() as conn:  # as if indexed by a SIFT that did not know categories
        conn.execute("UPDATE mail_messages SET category = NULL")
    state = index.get_state("gmail-imap")
    assert state.pop("categories") == icloud.CATEGORIES_VERSION
    index.set_state("gmail-imap", state)
    server.tabs[uid] = "promotions"
    fetched = len(server.fetched)

    run_sync(index, settings, store, server)
    assert len(server.fetched) == fetched  # nothing downloaded again: one search per tab
    searches = [c for c in server.commands if "X-GM-RAW" in c]
    run_sync(index, settings, store, server)

    assert [hit.category for hit in hits(index)] == ["promotions"]
    assert len([c for c in server.commands if "X-GM-RAW" in c]) == len(searches)  # only once
