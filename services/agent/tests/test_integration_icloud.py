"""iCloud Mail connector: connect and sync against a fake IMAP session, the IMAP parsers
against imaplib-style data, and the imaplib wrapper against canned server answers.
No network."""

from __future__ import annotations

import asyncio
import email.utils
import imaplib
import io
import json
import logging
import socket
import ssl
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx
import pytest

from sift_agent.config import SyncSettings
from sift_agent.integrations import ConnectorContext, icloud, provider_module
from sift_agent.integrations.base import AuthExpired, ConnectIO, SyncError, SyncReport
from sift_agent.integrations.secrets import SecretStore, generate_key, parse_key
from sift_agent.mail.index import MailHit, MailIndex, MailQuery, StoredMail
from sift_agent.sync import IndexWriter, sync_all

ADDRESS = "Me@iCloud.com"  # what the owner types
USERNAME = "Me"  # the IMAP user name the fake server accepts: the name part, as on iCloud
PASSWORD = "qwer-tyui-opas-dfgh"
NOW = datetime.now(UTC).replace(microsecond=0)


# ----- a fake IMAP server -----


@dataclass
class FakeMessage:
    raw: bytes
    flags: frozenset[str]
    internaldate: datetime


@dataclass
class FakeFolder:
    flags: tuple[str, ...] = ()
    uidvalidity: int = 1000
    uidnext: int = 1
    report_uidnext: bool = True
    messages: dict[int, FakeMessage] = field(default_factory=dict)

    def add(self, raw: bytes, *flags: str, days_ago: float = 1) -> int:
        uid = self.uidnext
        self.uidnext += 1
        self.messages[uid] = FakeMessage(raw, frozenset(flags), NOW - timedelta(days=days_ago))
        return uid


class FakeServer:
    """The mailbox, shared by the sessions of successive syncs."""

    def __init__(self) -> None:
        self.folders: dict[str, FakeFolder] = {}
        self.username = USERNAME
        self.password = PASSWORD
        self.sessions: list[FakeSession] = []
        self.commands: list[str] = []
        self.fetched: list[tuple[str, int]] = []  # every message handed out, in order
        self.fetched_sizes: list[int] = []
        self.fetches = 0
        self.drop_fetches: set[int] = set()  # these FETCHes (counted from 1) lose the connection
        self.refuse: set[str] = set()  # folders whose SELECT fails

    def folder(self, name: str, *flags: str, uidvalidity: int = 1000) -> FakeFolder:
        self.folders[name] = FakeFolder(flags=flags, uidvalidity=uidvalidity)
        return self.folders[name]

    async def open(self, host: str, port: int) -> FakeSession:
        session = FakeSession(self, host, port)
        self.sessions.append(session)
        return session


class FakeSession:
    def __init__(self, server: FakeServer, host: str, port: int) -> None:
        self.server = server
        self.address = (host, port)
        self.selected: FakeFolder | None = None
        self.selected_name = ""
        self.readonly: list[bool] = []
        self.logged_in = False
        self.logged_out = False

    async def login(self, username: str, password: str) -> None:
        self.server.commands.append(f"LOGIN {username}")
        if (username, password) != (self.server.username, self.server.password):
            raise icloud.ImapAuthError("sign-in rejected")
        self.logged_in = True

    async def list_folders(self) -> list[icloud.ImapFolder]:
        assert self.logged_in
        self.server.commands.append("LIST")
        return [
            icloud.ImapFolder(name, "/", frozenset(box.flags))
            for name, box in self.server.folders.items()
        ]

    async def select(self, folder: str, readonly: bool = True) -> icloud.SelectInfo:
        assert self.logged_in
        self.server.commands.append(f"SELECT {folder}")
        self.readonly.append(readonly)
        self.selected = None
        box = self.server.folders.get(folder)
        if box is None or folder in self.server.refuse:
            raise icloud.ImapCommandError("SELECT failed")
        self.selected, self.selected_name = box, folder
        uidnext = box.uidnext if box.report_uidnext else None
        return icloud.SelectInfo(box.uidvalidity, len(box.messages), uidnext)

    async def uid_search(self, criteria: str) -> list[int]:
        box = self.box()
        self.server.commands.append(f"SEARCH {criteria}")
        uids = set(box.messages)
        words = criteria.split()
        while words:
            key = words.pop(0).upper()
            if key == "UID":
                uids &= uid_range(words.pop(0), box)
            elif key == "SINCE":
                since = datetime.strptime(words.pop(0), "%d-%b-%Y").date()
                uids = {uid for uid in uids if box.messages[uid].internaldate.date() >= since}
            else:
                assert key == "ALL", criteria
        return sorted(uids)

    async def uid_fetch(self, uids: Sequence[int]) -> list[icloud.FetchedMessage]:
        box = self.box()
        self.server.fetches += 1
        self.server.commands.append(f"FETCH {icloud.uid_set(uids)}")
        if self.server.fetches in self.server.drop_fetches:
            raise icloud.ImapUnavailable("connection lost")
        found: list[icloud.FetchedMessage] = []
        for uid in uids:
            message = box.messages.get(uid)
            if message is None:
                continue
            raw = message.raw[: icloud.BODY_PEEK_BYTES]  # BODY.PEEK[]<0.262144>
            self.server.fetched.append((self.selected_name, uid))
            self.server.fetched_sizes.append(len(raw))
            found.append(icloud.FetchedMessage(uid, message.flags, message.internaldate, raw))
        return found

    async def uid_fetch_whole(self, uid: int) -> bytes | None:
        box = self.box()
        self.server.commands.append(f"FETCH WHOLE {uid}")
        message = box.messages.get(uid)
        return None if message is None else message.raw

    async def logout(self) -> None:
        self.logged_out = True

    def box(self) -> FakeFolder:
        assert self.selected is not None, "no folder selected"
        return self.selected


def uid_range(spec: str, box: FakeFolder) -> set[int]:
    """RFC 3501 UID sets: "*" is the highest UID, so "n:*" matches it even when n is above."""
    highest = max(box.messages, default=0)
    found: set[int] = set()
    for part in spec.split(","):
        first, _, last = part.partition(":")
        low = highest if first == "*" else int(first)
        high = low if not last else highest if last == "*" else int(last)
        low, high = sorted((low, high))
        found |= {uid for uid in box.messages if low <= uid <= high}
    return found


def mail(
    subject: str,
    *,
    sender: str = "Jane Doe <jane@example.com>",
    to: str = "Me <me@icloud.com>",
    body: str | None = None,
    html: str | None = None,
    headers: dict[str, str] | None = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = email.utils.format_datetime(NOW - timedelta(hours=1))
    message["Message-ID"] = email.utils.make_msgid(domain="mail.example.com")
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(body if body is not None else f"Hello, this is the text of {subject}.")
    if html is not None:
        message.add_alternative(html, subtype="html")
    return message.as_bytes(policy=policy.SMTP)


# ----- fixtures and helpers -----


@pytest.fixture
def settings(tmp_path: Path) -> SyncSettings:
    return SyncSettings(data_dir=tmp_path, secrets_key=generate_key(), mail_backfill_days=365)


@pytest.fixture
def store(settings: SyncSettings) -> SecretStore:
    assert settings.secrets_key is not None
    key = parse_key(settings.secrets_key.get_secret_value())
    return SecretStore(settings.credentials_path, key)


@pytest.fixture
def secrets(store: SecretStore) -> SecretStore:
    store.put(
        "account:icloud",
        {
            "username": USERNAME,
            "password": PASSWORD,
            "host": "imap.mail.me.com",
            "port": 993,
            "address": "me@icloud.com",
        },
    )
    return store


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def index(settings: SyncSettings) -> Iterator[MailIndex]:
    index = MailIndex.open(settings.index_path)
    index.ensure_account("icloud", "imap", "iCloud Mail")
    yield index
    index.close()


def run_sync(
    index: MailIndex,
    settings: SyncSettings,
    secrets: SecretStore,
    server: FakeServer,
    *,
    fetch_budget: int | None = None,
) -> SyncReport:
    """One sync into the real index. fetch_budget: FETCH commands until the time is up."""
    start = server.fetches
    writer = IndexWriter(
        index,
        "icloud",
        deadline=float("inf") if fetch_budget is None else fetch_budget,
        body_max_chars=settings.mail_body_max_chars,
        clock=lambda: float(server.fetches - start),
    )

    async def go() -> SyncReport:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=secrets, http=http)
            connector = icloud.build(ctx, session_factory=server.open)
            return await connector.sync(writer, index.get_state("icloud"))

    return asyncio.run(go())


def run_connect(
    settings: SyncSettings, store: SecretStore, server: FakeServer, io: ConnectIO
) -> str:
    async def go() -> str:
        async with httpx.AsyncClient() as http:
            ctx = ConnectorContext(settings=settings, secrets=store, http=http)
            return await icloud.connect(ctx, io, session_factory=server.open)

    return asyncio.run(go())


def hits(index: MailIndex, text: str | None = None) -> list[MailHit]:
    return index.search(MailQuery(text=text, account="icloud"), sort="oldest", limit=50).hits


def subjects(index: MailIndex) -> set[str]:
    return {hit.subject for hit in hits(index)}


def stored(index: MailIndex, hit: MailHit) -> StoredMail:
    mail = index.get(hit.id)
    assert mail is not None
    return mail


def folder_state(index: MailIndex, name: str = "INBOX") -> dict[str, Any]:
    return index.get_state("icloud")["folders"][name]


# ----- connect -----


def test_connect_checks_the_password_and_stores_it(
    settings: SyncSettings, store: SecretStore, server: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    server.folder("INBOX")
    said: list[str] = []
    io = ConnectIO(
        say=said.append, ask=lambda _: f"  {ADDRESS} ", ask_secret=lambda _: f" {PASSWORD}\n"
    )

    assert run_connect(settings, store, server, io) == "me@icloud.com"

    assert store.get("account:icloud") == {
        "integration": "icloud",
        "username": USERNAME,
        "password": PASSWORD,
        "host": "imap.mail.me.com",
        "port": 993,
        "address": "me@icloud.com",
    }
    [session] = server.sessions
    assert session.address == ("imap.mail.me.com", 993)
    assert server.commands == [f"LOGIN {USERNAME}", "SELECT INBOX"]
    assert session.readonly == [True]
    assert session.logged_out
    shown = "\n".join(said)
    assert "account.apple.com" in shown
    assert "Sign-In and Security > App-Specific Passwords" in shown
    assert "two-factor authentication" in shown
    assert PASSWORD not in shown
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize(
    ("address", "tried"),
    [
        (ADDRESS, [USERNAME, ADDRESS]),  # the name part is refused, then the whole address works
        ("Me@example.org", ["Me@example.org"]),  # a custom domain: only the whole address
    ],
)
def test_connect_falls_back_to_the_whole_address(
    index: MailIndex,
    settings: SyncSettings,
    store: SecretStore,
    server: FakeServer,
    address: str,
    tried: list[str],
) -> None:
    server.folder("INBOX").add(mail("Hello"))
    server.username = address
    io = ConnectIO(say=lambda _: None, ask=lambda _: address, ask_secret=lambda _: PASSWORD)

    assert run_connect(settings, store, server, io) == address.lower()

    record = store.get("account:icloud")
    assert record is not None
    assert (record["username"], record["address"]) == (address, address.lower())
    assert [c for c in server.commands if c.startswith("LOGIN")] == [f"LOGIN {u}" for u in tried]
    assert len(server.sessions) == len(tried)
    assert all(session.logged_out for session in server.sessions)
    assert run_sync(index, settings, store, server) == SyncReport(1, 0, True)
    [account] = index.overview()
    assert account.address == address.lower()


def test_connect_with_a_rejected_password_stores_nothing(
    settings: SyncSettings, store: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX")
    server.password = "another-password"
    io = ConnectIO(say=lambda _: None, ask=lambda _: ADDRESS, ask_secret=lambda _: PASSWORD)

    with pytest.raises(AuthExpired) as raised:
        run_connect(settings, store, server, io)

    assert PASSWORD not in str(raised.value)
    assert store.get("account:icloud") is None
    assert server.commands == [f"LOGIN {USERNAME}", f"LOGIN {ADDRESS}"]
    assert len(server.sessions) == 2
    assert all(session.logged_out for session in server.sessions)


@pytest.mark.parametrize(("address", "password"), [("me", PASSWORD), ("me@icloud.com", "  ")])
def test_connect_refuses_bad_input_before_signing_in(
    settings: SyncSettings, store: SecretStore, server: FakeServer, address: str, password: str
) -> None:
    io = ConnectIO(say=lambda _: None, ask=lambda _: address, ask_secret=lambda _: password)
    with pytest.raises(SyncError):
        run_connect(settings, store, server, io)
    assert server.sessions == []
    assert store.get("account:icloud") is None


# ----- sync -----


def test_backfill_indexes_inbox_sent_and_custom_folders_only(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX", "\\HasNoChildren")
    inbox.add(mail("Lease renewal"), "\\Seen")
    inbox.add(mail("Water heater repair"))
    server.folder("Sent Messages", "\\Sent", "\\HasNoChildren").add(
        mail("Re: Lease renewal", sender="Me <me@icloud.com>", to="Office <leasing@apts.com>")
    )
    server.folder("Projects").add(mail("Kitchen quote"))
    server.folder("Folders", "\\Noselect", "\\HasChildren")
    server.folder("Folders/Receipts").add(mail("Your receipt"))
    server.folder("Junk").add(mail("You won a prize"))  # iCloud's name, without a flag
    server.folder("Spam", "\\Junk").add(mail("Cheap pills"))
    server.folder("Deleted Messages", "\\Trash").add(mail("Old newsletter"))
    server.folder("Drafts").add(mail("Unfinished draft"))

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=5, deleted=0, complete=True)
    assert index.provider_ids("icloud") == {
        "INBOX/1000/1",
        "INBOX/1000/2",
        "Sent Messages/1000/1",
        "Projects/1000/1",
        "Folders/Receipts/1000/1",
    }
    assert {hit.subject: hit.folder for hit in hits(index)} == {
        "Lease renewal": "Inbox",
        "Water heater repair": "Inbox",
        "Re: Lease renewal": "Sent Messages",
        "Kitchen quote": "Projects",
        "Your receipt": "Folders/Receipts",
    }
    # INBOX first and newest first, then Sent, then the other folders by name
    assert server.fetched == [
        ("INBOX", 2),
        ("INBOX", 1),
        ("Sent Messages", 1),
        ("Folders/Receipts", 1),
        ("Projects", 1),
    ]
    session = server.sessions[0]
    assert all(session.readonly)
    assert session.logged_out
    state = index.get_state("icloud")
    assert set(state["folders"]) == {"INBOX", "Sent Messages", "Projects", "Folders/Receipts"}
    assert state["folders"]["INBOX"] == {
        "uidvalidity": 1000,
        "last_uid": 2,
        "backfill_below": 1,
        "complete": True,
    }


def test_sent_mail_is_from_me_and_unread_follows_the_seen_flag(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    inbox.add(mail("Read already"), "\\Seen", "\\Answered")
    inbox.add(mail("Not read yet"), "$NotJunk")
    inbox.add(mail("Note to self", sender="Me <me@icloud.com>"), "\\SEEN")
    server.folder("Sent Messages").add(  # recognized by iCloud's name
        mail("Sent from an alias", sender="Me <alias@icloud.com>"), "\\Seen"
    )

    run_sync(index, settings, secrets, server)

    found = {hit.subject: hit for hit in hits(index)}
    # Only the Sent folder counts: a From header with the owner's address can be forged.
    assert {subject for subject, hit in found.items() if hit.from_me} == {"Sent from an alias"}
    assert index.count(MailQuery(account="icloud", from_me=True)).total == 1
    assert {subject: stored(index, hit).unread for subject, hit in found.items()} == {
        "Read already": False,
        "Not read yet": True,
        "Note to self": False,
        "Sent from an alias": False,
    }
    assert index.overview()[0].address == "me@icloud.com"


def test_html_message_is_indexed_as_text(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    html = (
        "<html><head><style>p { color: red }</style></head><body>"
        "<p>Your <b>order</b> has shipped.</p><p>Track it online.</p></body></html>"
    )
    server.folder("INBOX").add(mail("Order update", body="View in browser", html=html))

    run_sync(index, settings, secrets, server)

    body = stored(index, hits(index, "shipped")[0]).body
    assert "Your order has shipped." in body
    assert "Track it online." in body
    assert "<" not in body
    assert "color" not in body


def test_large_message_is_fetched_partially_and_still_parses(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    message = EmailMessage()
    message["From"] = "Studio <studio@example.com>"
    message["To"] = "Me <me@icloud.com>"
    message["Subject"] = "Floor plans"
    message["Message-ID"] = "<plans@example.com>"
    message.set_content("The floor plans for the kitchen are attached. Tell me what you think.")
    message.add_attachment(
        bytes(range(256)) * 2400, maintype="application", subtype="pdf", filename="plans.pdf"
    )
    raw = message.as_bytes(policy=policy.SMTP)
    assert len(raw) > 2 * icloud.BODY_PEEK_BYTES
    server.folder("INBOX").add(raw)

    report = run_sync(index, settings, secrets, server)

    assert report.upserted == 1
    assert server.fetched_sizes == [icloud.BODY_PEEK_BYTES]
    hit = hits(index, "floor plans")[0]
    assert hit.attachment_names == ["plans.pdf"]
    assert "plans for the kitchen are attached" in stored(index, hit).body


def test_incremental_sync_fetches_only_new_mail(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    inbox.add(mail("First"))
    inbox.add(mail("Second"))
    run_sync(index, settings, secrets, server)
    server.fetched.clear()
    inbox.add(mail("Third"))

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=1, deleted=0, complete=True)
    assert server.fetched == [("INBOX", 3)]
    assert subjects(index) == {"First", "Second", "Third"}
    assert folder_state(index)["last_uid"] == 3


def test_empty_uid_range_does_not_fetch_the_newest_mail_again(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    inbox.add(mail("Only one"))
    run_sync(index, settings, secrets, server)
    server.commands.clear()
    assert uid_range("2:*", inbox) == {1}  # the server answers "UID 2:*" with UID 1

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=0, deleted=0, complete=True)
    assert "SEARCH UID 2:*" in server.commands
    assert not [command for command in server.commands if command.startswith("FETCH")]
    assert folder_state(index)["last_uid"] == 1


def test_deleted_and_moved_mail_leaves_the_index(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    for subject in ("Keep", "Delete", "Move"):
        inbox.add(mail(subject))
    archive = server.folder("Archive", "\\Archive")
    run_sync(index, settings, secrets, server)
    del inbox.messages[2]
    archive.add(inbox.messages.pop(3).raw)

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=1, deleted=2, complete=True)
    assert index.provider_ids("icloud") == {"INBOX/1000/1", "Archive/1000/1"}
    assert {hit.subject: hit.folder for hit in hits(index)} == {"Keep": "Inbox", "Move": "Archive"}


def test_new_uidvalidity_starts_the_folder_over(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX", uidvalidity=1000)
    inbox.add(mail("Alpha"))
    inbox.add(mail("Beta"))
    run_sync(index, settings, secrets, server)
    renumbered = server.folder("INBOX", uidvalidity=2000)
    for message in inbox.messages.values():
        renumbered.add(message.raw)
    renumbered.add(mail("Gamma"))

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=3, deleted=2, complete=True)
    assert index.provider_ids("icloud") == {"INBOX/2000/1", "INBOX/2000/2", "INBOX/2000/3"}
    assert subjects(index) == {"Alpha", "Beta", "Gamma"}
    assert folder_state(index)["uidvalidity"] == 2000


def test_subfolders_are_not_mistaken_for_their_parent(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX")
    work = server.folder("Work", uidvalidity=7)
    work.add(mail("Parent folder mail"))
    server.folder("Work/7", uidvalidity=1).add(mail("Child folder mail"))  # "Work/7/1/1"
    run_sync(index, settings, secrets, server)
    server.folder("Work", uidvalidity=8).add(work.messages[1].raw)

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=1, deleted=1, complete=True)
    assert index.provider_ids("icloud") == {"Work/8/1", "Work/7/1/1"}


def test_time_budget_checkpoints_and_the_next_run_resumes(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    for n in range(1, 121):
        inbox.add(mail(f"Message {n}"), days_ago=121 - n)

    first = run_sync(index, settings, secrets, server, fetch_budget=1)

    assert first == SyncReport(upserted=50, deleted=0, complete=False)
    assert index.provider_ids("icloud") == {f"INBOX/1000/{uid}" for uid in range(71, 121)}
    assert folder_state(index) == {
        "uidvalidity": 1000,
        "last_uid": 120,
        "backfill_below": 71,
        "complete": False,
    }
    assert server.sessions[-1].logged_out
    inbox.add(mail("Arrived in between"))

    second = run_sync(index, settings, secrets, server)

    assert second == SyncReport(upserted=71, deleted=0, complete=True)
    assert server.fetched[50] == ("INBOX", 121)  # new mail first, then the rest of the backfill
    assert sorted(uid for _, uid in server.fetched) == list(range(1, 122))  # nothing twice
    assert index.count(MailQuery(account="icloud")).total == 121


def test_a_lost_connection_is_reopened_and_the_sync_carries_on(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    for n in range(1, 121):
        inbox.add(mail(f"Message {n}"))
    server.drop_fetches = {2}  # after the first batch of 50

    assert run_sync(index, settings, secrets, server) == SyncReport(120, 0, True)

    assert len(server.sessions) == 2
    assert all(session.logged_out for session in server.sessions)
    assert sorted(uid for _, uid in server.fetched) == list(range(1, 121))  # nothing twice
    assert folder_state(index)["complete"] is True


def test_a_connection_that_keeps_dropping_is_given_up_with_the_progress_kept(
    index: MailIndex,
    settings: SyncSettings,
    secrets: SecretStore,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(icloud, "FETCH_BATCH", 10)
    inbox = server.folder("INBOX")
    for n in range(1, 61):
        inbox.add(mail(f"Message {n}"))
    server.drop_fetches = {2, 4, 6}  # every session gets one batch through, then drops

    with pytest.raises(SyncError) as raised:
        run_sync(index, settings, secrets, server)

    assert type(raised.value) is SyncError
    assert "connection lost" in str(raised.value)
    assert PASSWORD not in str(raised.value)
    assert ADDRESS.lower() not in str(raised.value).lower()
    assert len(server.sessions) == 1 + icloud.MAX_RECONNECTS
    assert all(session.logged_out for session in server.sessions)
    assert len(index.provider_ids("icloud")) == 30
    assert folder_state(index)["backfill_below"] == 31
    server.drop_fetches.clear()
    assert run_sync(index, settings, secrets, server) == SyncReport(30, 0, True)
    assert sorted(uid for _, uid in server.fetched) == list(range(1, 61))  # nothing twice


def test_a_connection_lost_before_any_progress_is_not_reopened(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX").add(mail("Hello"))
    server.drop_fetches = {1}

    with pytest.raises(SyncError, match="connection lost"):
        run_sync(index, settings, secrets, server)

    assert len(server.sessions) == 1
    assert server.sessions[0].logged_out
    assert index.provider_ids("icloud") == set()
    server.drop_fetches.clear()
    assert run_sync(index, settings, secrets, server) == SyncReport(1, 0, True)


def test_rejected_password_asks_to_reconnect(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX").add(mail("Hello"))
    server.password = "a-revoked-password"

    with pytest.raises(AuthExpired) as raised:
        run_sync(index, settings, secrets, server)

    assert str(raised.value) == (
        "iCloud rejected the app-specific password: create a new one."
        " Run `make connect-icloud` again."
    )
    assert server.sessions[0].logged_out
    assert index.provider_ids("icloud") == set()


def test_missing_credentials_ask_to_connect(
    index: MailIndex, settings: SyncSettings, store: SecretStore, server: FakeServer
) -> None:
    with pytest.raises(AuthExpired, match="make connect-icloud"):
        run_sync(index, settings, store, server)
    assert server.sessions == []


def test_backfill_window_holds_and_old_mail_is_not_fetched_later(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    inbox.add(mail("Ancient"), days_ago=400)
    inbox.add(mail("Recent"), days_ago=10)
    server.folder("Archive").add(mail("Also ancient"), days_ago=500)

    run_sync(index, settings, secrets, server)
    assert subjects(index) == {"Recent"}
    server.fetched.clear()

    assert run_sync(index, settings, secrets, server) == SyncReport(0, 0, True)
    assert server.fetched == []


def test_missing_uidnext_falls_back_to_the_highest_uid(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    inbox = server.folder("INBOX")
    inbox.report_uidnext = False
    inbox.add(mail("Old"), days_ago=400)
    inbox.add(mail("New"), days_ago=1)

    run_sync(index, settings, secrets, server)

    assert server.commands[:4] == [f"LOGIN {USERNAME}", "LIST", "SELECT INBOX", "SEARCH ALL"]
    assert subjects(index) == {"New"}
    assert folder_state(index)["last_uid"] == 2
    server.fetched.clear()
    run_sync(index, settings, secrets, server)
    assert server.fetched == []


def test_folder_names_are_decoded_for_display_only(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX")
    server.folder("R&AOk-sum&AOk-").add(mail("Cover letter"))

    run_sync(index, settings, secrets, server)

    assert index.provider_ids("icloud") == {"R&AOk-sum&AOk-/1000/1"}
    assert hits(index)[0].folder == "Résumé"
    assert "SELECT R&AOk-sum&AOk-" in server.commands


def test_vanished_folder_leaves_the_index(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX").add(mail("Stays"))
    server.folder("Old Project").add(mail("Goes"))
    run_sync(index, settings, secrets, server)
    del server.folders["Old Project"]

    report = run_sync(index, settings, secrets, server)

    assert report == SyncReport(upserted=0, deleted=1, complete=True)
    assert subjects(index) == {"Stays"}
    assert set(index.get_state("icloud")["folders"]) == {"INBOX"}


def test_apple_notes_are_not_indexed(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX").add(mail("Real email"))
    server.folder("Notes").add(
        mail(
            "Grocery list",
            sender="Me <me@icloud.com>",
            headers={"X-Uniform-Type-Identifier": "com.apple.mail-note"},
        )
    )

    run_sync(index, settings, secrets, server)

    assert subjects(index) == {"Real email"}
    assert folder_state(index, "Notes")["complete"] is True


def test_a_refused_folder_does_not_stop_the_others(
    index: MailIndex, settings: SyncSettings, secrets: SecretStore, server: FakeServer
) -> None:
    server.folder("INBOX").add(mail("Inbox mail"))
    server.folder("Projects").add(mail("Project mail"))
    server.refuse.add("Projects")

    with pytest.raises(SyncError, match="1 folder"):
        run_sync(index, settings, secrets, server)

    assert subjects(index) == {"Inbox mail"}
    assert server.commands.count("SELECT Projects") == 1
    server.refuse.clear()
    assert run_sync(index, settings, secrets, server) == SyncReport(1, 0, True)
    assert subjects(index) == {"Inbox mail", "Project mail"}


def test_logs_hold_counts_but_no_mail_content_or_secrets(
    index: MailIndex,
    settings: SyncSettings,
    secrets: SecretStore,
    server: FakeServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    server.folder("INBOX").add(mail("Confidential lawsuit", sender="Lawyer <counsel@firm.test>"))
    server.folder("Private Matters").add(mail("Another subject"))
    server.refuse.add("Private Matters")

    with pytest.raises(SyncError):
        run_sync(index, settings, secrets, server)

    logged = "\n".join(
        record.getMessage() + json.dumps(getattr(record, "fields", {}), default=str)
        for record in caplog.records
    )
    assert "icloud sync stats" in logged
    for secret in (
        "Confidential",
        "counsel@firm.test",
        "Lawyer",
        "Private Matters",
        "Another subject",
        ADDRESS.lower(),
        PASSWORD,
    ):
        assert secret.lower() not in logged.lower()


def test_sync_all_runs_the_connector_and_reports_a_revoked_password(
    settings: SyncSettings,
    secrets: SecretStore,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert provider_module("icloud") is icloud
    monkeypatch.setattr(icloud, "open_imap_session", server.open)
    server.folder("INBOX").add(mail("Hello from iCloud"))
    server.password = "a-revoked-password"

    summary = asyncio.run(sync_all(settings, secrets=secrets))

    assert summary["icloud"] == {
        "upserted": 0,
        "deleted": 0,
        "complete": False,
        "error": icloud.AUTH_REJECTED,
    }
    server.password = PASSWORD
    summary = asyncio.run(sync_all(settings, secrets=secrets))
    assert summary["icloud"] == {"upserted": 1, "deleted": 0, "complete": True, "error": None}
    index = MailIndex.open_readonly(settings.index_path)
    assert index is not None
    try:
        [account] = index.overview()
        assert (account.provider, account.display_name) == ("imap", "iCloud Mail")
        assert (account.address, account.messages, account.last_error) == ("me@icloud.com", 1, None)
    finally:
        index.close()


# ----- IMAP syntax -----


def test_plan_folders_orders_and_excludes() -> None:
    folders = [
        icloud.ImapFolder("Projects"),
        icloud.ImapFolder("Junk"),
        icloud.ImapFolder("INBOX"),
        icloud.ImapFolder("Deleted Messages", flags=frozenset({"\\Trash"})),
        icloud.ImapFolder("Sent Messages"),
        icloud.ImapFolder("Archive", flags=frozenset({"\\Archive"})),
        icloud.ImapFolder("Drafts"),
        icloud.ImapFolder("Parent", flags=frozenset({"\\NoSelect"})),
        icloud.ImapFolder("Caf\xe9"),  # not modified UTF-7: cannot be selected
        icloud.ImapFolder("INBOX"),
    ]
    assert [(f.name, f.display, f.sent) for f in icloud.plan_folders(folders)] == [
        ("INBOX", "Inbox", False),
        ("Sent Messages", "Sent Messages", True),
        ("Archive", "Archive", False),
        ("Projects", "Projects", False),
    ]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("INBOX", "Inbox"),
        ("Sent Messages", "Sent Messages"),
        ("R&AOk-sum&AOk-", "Résumé"),
        ("~peter/mail/&U,BTFw-/&ZeVnLIqe-", "~peter/mail/台北/日本語"),  # RFC 3501's example
        ("Tom &- Jerry", "Tom & Jerry"),
        ("Broken &AOk", "Broken &AOk"),
        ("Bad &!!!-", "Bad &!!!-"),
        ("Odd &AA-", "Odd &AA-"),  # one byte is not UTF-16
    ],
)
def test_folder_display_names(name: str, shown: str) -> None:
    assert icloud.ImapFolder(name).display_name == shown


def test_parse_list_response_reads_every_name_form() -> None:
    literal = b'Say "hi" \\ me'
    data = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Sent) "/" "Sent Messages"',
        b'(\\Noselect \\HasChildren) "/" Folders',
        (b'(\\HasNoChildren) "/" {%d}' % len(literal), literal),
        b"",
        b'(\\HasNoChildren) NIL "Flat"',
        b'(\\HasNoChildren) "/" "Quote \\"in\\" name" ("CHILDINFO" ("SUBSCRIBED"))',
        None,
        b'(\\HasNoChildren) "/" "R&AOk-sum&AOk-"',
    ]
    folders = icloud.parse_list_response(data)
    assert [(f.name, f.delimiter, set(f.flags)) for f in folders] == [
        ("INBOX", "/", {"\\HasNoChildren"}),
        ("Sent Messages", "/", {"\\HasNoChildren", "\\Sent"}),
        ("Folders", "/", {"\\Noselect", "\\HasChildren"}),
        ('Say "hi" \\ me', "/", {"\\HasNoChildren"}),
        ("Flat", None, {"\\HasNoChildren"}),
        ('Quote "in" name', "/", {"\\HasNoChildren"}),
        ("R&AOk-sum&AOk-", "/", {"\\HasNoChildren"}),
    ]
    assert icloud.parse_list_response([None]) == []


def test_parse_fetch_response_reads_items_around_the_literal() -> None:
    first = b"From: a@example.com\r\nSubject: One\r\n\r\nBody one\r\n"
    second = b"Subject: Two\r\n\r\nBody two\r\n"
    data = [
        (
            b'1 (UID 3 FLAGS (\\Seen $NotJunk) INTERNALDATE "05-Dec-2026 09:15:00 -0800"'
            b" BODY[]<0> {%d}" % len(first),
            first,
        ),
        b")",
        (b"2 (BODY[]<0> {%d}" % len(second), second),
        b' UID 4 FLAGS () INTERNALDATE " 7-Jan-2026 10:00:00 +0000")',
        b"3 (UID 5 FLAGS (\\Seen) BODY[]<0> NIL)",  # gone meanwhile
        b"4 (FLAGS (\\Seen \\Flagged))",  # an unsolicited flag update
        b'5 (UID 6 FLAGS (\\Seen) BODY[]<0> "Subject: tiny")',
        b"6 (UID 7 FLAGS (\\Seen))",  # one message split over two responses
        (b"6 (BODY[]<0> {%d}" % len(first), first),
        b")",
    ]
    messages = {m.uid: m for m in icloud.parse_fetch_response(data)}
    assert set(messages) == {3, 4, 6, 7}
    assert messages[3].flags == {"\\Seen", "$NotJunk"}
    assert messages[3].internaldate == datetime(
        2026, 12, 5, 9, 15, tzinfo=timezone(-timedelta(hours=8))
    )
    assert messages[3].raw == first
    assert (messages[4].flags, messages[4].raw) == (frozenset(), second)
    assert messages[4].internaldate == datetime(2026, 1, 7, 10, 0, tzinfo=UTC)
    assert messages[6].raw == b"Subject: tiny"
    assert (messages[7].flags, messages[7].raw) == ({"\\Seen"}, first)


def test_parse_search_response() -> None:
    assert icloud.parse_search_response([b"5 3 9 3"]) == [3, 5, 9]
    assert icloud.parse_search_response([b""]) == []
    assert icloud.parse_search_response([None]) == []
    assert icloud.parse_search_response([b"1 2", b"10 (MODSEQ 917162500)"]) == [1, 2, 10]


def test_parse_internaldate() -> None:
    assert icloud.parse_internaldate(b"17-Jul-1996 02:44:25 -0700") == datetime(
        1996, 7, 17, 2, 44, 25, tzinfo=timezone(timedelta(hours=-7))
    )
    assert icloud.parse_internaldate(" 1-jan-2025 00:00:00 +0530") == datetime(
        2025, 1, 1, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    for bad in (None, b"", b"17-Foo-1996 02:44:25 -0700", b"31-Feb-2025 00:00:00 +0000", [b"x"]):
        assert icloud.parse_internaldate(bad) is None


def test_imap_syntax_helpers() -> None:
    assert icloud.quote_string('Say "hi" \\ me') == '"Say \\"hi\\" \\\\ me"'
    assert icloud.uid_set([9, 1, 2, 3, 7, 3]) == "1:3,7,9"
    assert icloud.uid_set([42]) == "42"
    assert icloud.imap_date(date(2025, 3, 7)) == "07-Mar-2025"
    assert icloud.split_provider_id("Work/Projects/12/345") == ("Work/Projects", 12, 345)
    assert icloud.split_provider_id("INBOX/x/1") is None


# ----- the imaplib wrapper, against canned server answers -----


class ScriptedIMAP4(imaplib.IMAP4):
    """imaplib's own protocol code, reading canned answers instead of a socket."""

    def __init__(self, answer: Callable[[str], bytes]) -> None:
        self.answer = answer
        self.sent: list[str] = []
        self.incoming = bytearray()
        self.closed = False
        super().__init__("imap.test", 993)

    def open(self, host: str = "", port: int = 993, timeout: float | None = None) -> None:
        self.host, self.port = host, port
        self.incoming += b"* OK IMAP4rev1 Service Ready\r\n"

    def send(self, data: bytes) -> None:
        tag, _, command = data.decode().removesuffix("\r\n").partition(" ")
        self.sent.append(command)
        self.incoming += self.answer(command).replace(b"<tag>", tag.encode())

    def readline(self) -> bytes:
        end = self.incoming.find(b"\n") + 1 or len(self.incoming)
        line = bytes(self.incoming[:end])
        del self.incoming[:end]
        return line

    def read(self, size: int) -> bytes:
        chunk = bytes(self.incoming[:size])
        del self.incoming[:size]
        return chunk

    def shutdown(self) -> None:
        self.closed = True


RAW = b"From: Jane <jane@example.com>\r\nSubject: Hello\r\n\r\nHi there.\r\n"
ODD_NAME = b'Say "hi"'
ANSWERS = {
    "CAPABILITY": b"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n<tag> OK CAPABILITY completed\r\n",
    "LOGIN": b"<tag> OK [CAPABILITY IMAP4rev1] Logged in\r\n",
    "LIST": (
        b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n'
        b'* LIST (\\HasNoChildren \\Sent) "/" "Sent Messages"\r\n'
        b'* LIST (\\HasNoChildren) "/" {%d}\r\n%b\r\n'
        b"<tag> OK LIST completed\r\n" % (len(ODD_NAME), ODD_NAME)
    ),
    "EXAMINE": (
        b"* FLAGS (\\Answered \\Flagged \\Deleted \\Seen \\Draft)\r\n"
        b"* OK [PERMANENTFLAGS ()] No permanent flags permitted\r\n"
        b"* 172 EXISTS\r\n"
        b"* 0 RECENT\r\n"
        b"* OK [UIDVALIDITY 3857529045] UIDs valid\r\n"
        b"* OK [UIDNEXT 4392] Predicted next UID\r\n"
        b"<tag> OK [READ-ONLY] EXAMINE completed\r\n"
    ),
    "UID SEARCH": b"* SEARCH 3 4 5 9\r\n<tag> OK SEARCH completed\r\n",
    "UID FETCH": (
        b'* 1 FETCH (UID 3 FLAGS (\\Seen) INTERNALDATE "05-Dec-2026 09:15:00 -0800"'
        b" BODY[]<0> {%d}\r\n%b)\r\n"
        % (len(RAW), RAW)
        + b"* 2 FETCH (BODY[]<0> {%d}\r\n%b UID 4 FLAGS ()"
        b' INTERNALDATE "06-Dec-2026 10:00:00 +0000")\r\n'
        % (len(RAW), RAW)
        + b"* 3 FETCH (UID 5 FLAGS (\\Seen) BODY[]<0> NIL)\r\n"
        + b"* 4 FETCH (FLAGS (\\Seen \\Flagged))\r\n"
        + b"<tag> OK FETCH completed\r\n"
    ),
    "LOGOUT": b"* BYE Logging out\r\n<tag> OK LOGOUT completed\r\n",
}


def answer(command: str, **overrides: bytes) -> bytes:
    """The canned answer for a command line, by its longest matching prefix."""
    answers = {**ANSWERS, **overrides}
    for prefix in sorted(answers, key=len, reverse=True):
        if command.startswith(prefix):
            return answers[prefix]
    return b"<tag> BAD Unexpected command\r\n"


def test_imaplib_session_speaks_imap_through_imaplib() -> None:
    imap = ScriptedIMAP4(answer)
    session = icloud.ImaplibSession(imap)

    async def go() -> tuple[Any, ...]:
        await session.login(ADDRESS, 'pa"ss\\word')
        folders = await session.list_folders()
        info = await session.select("Sent Messages")
        uids = await session.uid_search("UID 1:* SINCE 01-Jan-2026")
        messages = await session.uid_fetch([3, 4, 5, 9])
        await session.logout()
        return folders, info, uids, messages

    folders, info, uids, messages = asyncio.run(go())

    assert imap.sent == [
        "CAPABILITY",
        f'LOGIN "{ADDRESS}" "pa\\"ss\\\\word"',
        'LIST "" *',
        'EXAMINE "Sent Messages"',
        "UID SEARCH UID 1:* SINCE 01-Jan-2026",
        "UID FETCH 3:5,9 (UID FLAGS INTERNALDATE BODY.PEEK[]<0.262144>)",
        "LOGOUT",
    ]
    assert [(f.name, "\\Sent" in f.flags) for f in folders] == [
        ("INBOX", False),
        ("Sent Messages", True),
        ('Say "hi"', False),
    ]
    assert info == icloud.SelectInfo(uidvalidity=3857529045, exists=172, uidnext=4392)
    assert uids == [3, 4, 5, 9]
    assert [(m.uid, set(m.flags), m.raw) for m in messages] == [
        (3, {"\\Seen"}, RAW),
        (4, set(), RAW),
    ]
    assert messages[1].internaldate == datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    assert imap.closed


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (b"<tag> NO [AUTHENTICATIONFAILED] Authentication failed.\r\n", icloud.ImapAuthError),
        (b"<tag> NO LOGIN failed\r\n", icloud.ImapAuthError),
        (b"<tag> BAD Invalid arguments\r\n", icloud.ImapAuthError),
        (b"<tag> NO [UNAVAILABLE] Try again later\r\n", icloud.ImapUnavailable),
    ],
)
def test_imaplib_session_classifies_sign_in_answers(
    reply: bytes, error: type[icloud.ImapError]
) -> None:
    imap = ScriptedIMAP4(lambda command: answer(command, LOGIN=reply))
    with pytest.raises(error) as raised:
        asyncio.run(icloud.ImaplibSession(imap).login(USERNAME, PASSWORD))
    assert PASSWORD not in str(raised.value)


@pytest.mark.parametrize("hangup", [b"", b"* BYE Server going down\r\n"])
def test_imaplib_session_survives_a_refusal_but_not_a_hangup(hangup: bytes) -> None:
    overrides = {'EXAMINE "Gone"': b"<tag> NO [NONEXISTENT] Unknown Mailbox\r\n"}
    imap = ScriptedIMAP4(lambda command: answer(command, **overrides, **{"UID SEARCH": hangup}))
    session = icloud.ImaplibSession(imap)

    async def go() -> None:
        await session.login(USERNAME, PASSWORD)
        with pytest.raises(icloud.ImapCommandError):
            await session.select("Gone")
        assert (await session.select("INBOX")).uidvalidity == 3857529045
        with pytest.raises(icloud.ImapUnavailable, match="connection lost"):
            await session.uid_search("ALL")
        with pytest.raises(icloud.ImapUnavailable):
            await session.uid_fetch([1])
        await session.logout()

    asyncio.run(go())

    assert imap.sent[2:] == ['EXAMINE "Gone"', 'EXAMINE "INBOX"', "UID SEARCH ALL"]
    assert imap.closed


def test_long_search_answers_fit_on_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    line = b"* SEARCH " + b" ".join(b"%d" % uid for uid in range(1, 200_001)) + b"\r\n"
    assert len(line) > 1_000_000  # imaplib's own limit
    client = icloud.IMAP4SSLClient.__new__(icloud.IMAP4SSLClient)
    client.file = io.BytesIO(line)
    assert client.readline() == line

    monkeypatch.setattr(icloud, "MAX_LINE_BYTES", 100)
    client.file = io.BytesIO(line)
    with pytest.raises(imaplib.IMAP4.abort):  # the line's tail is unread: the session is lost
        client.readline()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (ConnectionRefusedError(61, "Connection refused"), "connection refused"),
        (TimeoutError("timed out"), "timed out"),
        (ssl.SSLCertVerificationError(1, "certificate verify failed"), "certificate check"),
        (socket.gaierror(8, "nodename nor servname provided"), "host not found"),
        (imaplib.IMAP4.abort("socket error: EOF"), "connection lost"),
    ],
)
def test_connection_failures_have_safe_reasons(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException, reason: str
) -> None:
    def refuse(*args: object, **kwargs: object) -> imaplib.IMAP4:
        raise failure

    monkeypatch.setattr(icloud, "IMAP4SSLClient", refuse)
    with pytest.raises(icloud.ImapUnavailable, match=reason):
        asyncio.run(icloud.open_imap_session("imap.mail.me.com", 993))
