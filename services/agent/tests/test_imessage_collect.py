"""Messages (iMessage, SMS) collection: reading a fictional chat.db and Contacts database,
and sending the chats through the same bundle protocol as WhatsApp."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from sift_agent.chatcli import parse_payload
from sift_agent.chats.bundle import import_bundle
from sift_agent.chats.collect import chat_payload, load_state, plan, send
from sift_agent.chats.imessage_db import (
    MessagesError,
    attachment_path,
    chat_id_for_key,
    chat_key,
    check,
    decode_attributed_body,
    message_date,
    person,
    phone_key,
    read_chats,
    read_contacts,
    snapshot,
)
from sift_agent.chats.index import ChatIndex, ChatQuery
from sift_agent.chats.whatsapp_db import CORE_DATA_EPOCH
from sift_agent.config import SyncSettings
from sift_agent.media.index import MediaIndex, MediaQuery

SAM = "+15550001111"
LEE = "lee@example.com"
PRIYA = "+15550003333"
T0 = datetime(2026, 3, 14, 18, 30, tzinfo=UTC)


def ns(minutes: int) -> int:
    """Messages' date: nanoseconds since 2001."""
    return int((T0.timestamp() - CORE_DATA_EPOCH + minutes * 60) * 1_000_000_000)


def archived(text: str) -> bytes:
    """An NSAttributedString typedstream, as newer macOS stores a message's text."""
    data = text.encode()
    length = bytes([len(data)]) if len(data) < 0x80 else b"\x81" + len(data).to_bytes(2, "little")
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
        b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
        + length
        + data
        + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary\x00"
    )


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (640, 480), "blue").save(out, "JPEG")
    return out.getvalue()


class FakeMessages:
    """A small chat.db with Apple's table and column names, and an Attachments folder."""

    def __init__(self, root: Path) -> None:
        self.root = root / "Messages"
        (self.root / "Attachments" / "ab" / "01").mkdir(parents=True)
        self.db = sqlite3.connect(self.root / "chat.db")
        self.db.executescript(
            """
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT);
            CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, guid TEXT, style INTEGER,
                chat_identifier TEXT, service_name TEXT, display_name TEXT);
            CREATE TABLE message (ROWID INTEGER PRIMARY KEY, guid TEXT, text TEXT,
                attributedBody BLOB, handle_id INTEGER, service TEXT, date INTEGER,
                is_from_me INTEGER, associated_message_type INTEGER DEFAULT 0,
                item_type INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0);
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER,
                message_date INTEGER);
            CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
            CREATE TABLE attachment (ROWID INTEGER PRIMARY KEY, guid TEXT, filename TEXT,
                mime_type TEXT, transfer_name TEXT, total_bytes INTEGER, is_sticker INTEGER);
            CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
            """
        )
        self.db.executemany(
            "INSERT INTO handle VALUES (?, ?, ?)",
            [(1, SAM, "iMessage"), (2, SAM, "SMS"), (3, LEE, "iMessage"), (4, PRIYA, "iMessage")],
        )
        self.db.executemany(
            "INSERT INTO chat VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, f"iMessage;-;{SAM}", 45, SAM, "iMessage", ""),
                (2, f"SMS;-;{SAM}", 45, SAM, "SMS", ""),  # the same person by SMS: one chat
                (3, "iMessage;+;chat100", 43, "chat100", "iMessage", "Hiking crew"),
                (4, "iMessage;+;chat200", 43, "chat200", "iMessage", ""),
            ],
        )
        self.db.executemany(
            "INSERT INTO chat_handle_join VALUES (?, ?)", [(3, 3), (3, 4), (4, 3), (4, 4)]
        )
        self.message_id = 0
        photo = self.root / "Attachments" / "ab" / "01" / "IMG_0001.jpeg"
        photo.write_bytes(jpeg())
        self.photo = photo
        # Sam, one-to-one, over iMessage and SMS
        self.add(1, 1, "Dinner at Little Lantern on Friday?", 0)
        self.add(1, 0, "", 1, body=archived("Yes! Book for 7pm"))
        self.add(1, 1, 'Loved "Yes! Book for 7pm"', 2, reaction=2000)  # a tapback: left out
        self.add(2, 1, "Running 10 min late", 3, handle=2)  # by SMS
        photo_message = self.add(1, 1, "￼The menu", 4)
        self.attach(
            photo_message,
            "A1",
            f"~/{photo.relative_to(Path.home())}"
            if photo.is_relative_to(Path.home())
            else str(photo),
            "image/jpeg",
            "IMG_0001.jpeg",
        )
        sticker = self.add(1, 0, "￼", 5)
        self.attach(
            sticker,
            "A2",
            str(self.root / "Attachments" / "st.png"),
            "image/png",
            "st.png",
            sticker=True,
        )
        link = self.add(1, 1, "Look: little-lantern.example", 6)
        self.attach(
            link,
            "A3",
            str(self.root / "Attachments" / "x.pluginPayloadAttachment"),
            "",
            "x.pluginPayloadAttachment",
        )
        missing = self.add(1, 1, "￼", 7)
        self.attach(
            missing,
            "A4",
            str(self.root / "Attachments" / "gone.pdf"),
            "application/pdf",
            "Lease.pdf",
        )
        # A named group, and one without a name
        self.add(3, 0, "Trail at 8, parking lot B", 10, handle=3)
        self.add(3, 0, "Priya renamed the group", 11, handle=4, item_type=2)  # an event
        self.add(3, 1, "I'll bring snacks", 12)
        self.add(4, 0, "Book club moved to Thursday", 20, handle=4)
        self.db.commit()

    def add(
        self,
        chat: int,
        from_me: int,
        text: str,
        minutes: int,
        *,
        handle: int | None = None,
        body: bytes | None = None,
        reaction: int = 0,
        item_type: int = 0,
    ) -> int:
        self.message_id += 1
        mid = self.message_id
        sender = handle if handle is not None else (0 if from_me else 1)
        self.db.execute(
            "INSERT INTO message (ROWID, guid, text, attributedBody, handle_id, date, is_from_me,"
            " associated_message_type, item_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mid,
                f"M-{mid}",
                text or None,
                body,
                sender,
                ns(minutes),
                from_me,
                reaction,
                item_type,
            ),
        )
        self.db.execute("INSERT INTO chat_message_join VALUES (?, ?, ?)", (chat, mid, ns(minutes)))
        return mid

    def attach(
        self,
        message: int,
        guid: str,
        filename: str,
        mime: str,
        name: str,
        *,
        sticker: bool = False,
    ) -> None:
        cur = self.db.execute(
            "INSERT INTO attachment (guid, filename, mime_type, transfer_name, is_sticker)"
            " VALUES (?, ?, ?, ?, ?)",
            (guid, filename, mime, name, int(sticker)),
        )
        self.db.execute(
            "INSERT INTO message_attachment_join VALUES (?, ?)", (message, cur.lastrowid)
        )


def address_book(root: Path) -> Path:
    folder = root / "AddressBook"
    source = folder / "Sources" / "ABC"
    source.mkdir(parents=True)
    db = sqlite3.connect(source / "AddressBook-v22.abcddb")
    db.executescript(
        """
        CREATE TABLE ZABCDRECORD (Z_PK INTEGER PRIMARY KEY, ZFIRSTNAME TEXT, ZLASTNAME TEXT,
            ZORGANIZATION TEXT, ZNICKNAME TEXT);
        CREATE TABLE ZABCDPHONENUMBER (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER,
            ZFULLNUMBER TEXT);
        CREATE TABLE ZABCDEMAILADDRESS (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER,
            ZADDRESS TEXT);
        INSERT INTO ZABCDRECORD VALUES (1, 'Sam', 'Rivera', NULL, NULL),
            (2, 'Jordan', 'Lee', NULL, NULL), (3, 'Priya', 'Shah', NULL, NULL);
        INSERT INTO ZABCDPHONENUMBER VALUES (1, 1, '(555) 000-1111'), (2, 3, '+1 555 000 3333');
        INSERT INTO ZABCDEMAILADDRESS VALUES (1, 2, 'Lee@Example.com');
        """
    )
    db.commit()
    db.close()
    return folder


@pytest.fixture
def messages(tmp_path: Path) -> FakeMessages:
    return FakeMessages(tmp_path)


def read(messages: FakeMessages, contacts: dict[str, str] | None = None) -> list[Any]:
    with snapshot(messages.root / "chat.db") as conn:
        return read_chats(conn, messages.root, me="Alex", contacts=contacts)


def by_title(chats: list[Any]) -> dict[str, Any]:
    return {chat.title: chat for chat in chats}


# ----- reading -----


def test_conversations_senders_and_names_are_read(messages: FakeMessages, tmp_path: Path) -> None:
    contacts = read_contacts(address_book(tmp_path))
    chats = by_title(read(messages, contacts))

    assert set(chats) == {"Sam Rivera", "Hiking crew", "Jordan Lee, Priya Shah"}
    sam = chats["Sam Rivera"]
    assert sam.app == "imessage" and not sam.is_group
    texts = [(m.sender, m.text, m.kind) for m in sam.messages]
    assert texts == [
        ("Alex", "Dinner at Little Lantern on Friday?", "text"),
        ("Sam Rivera", "Yes! Book for 7pm", "text"),  # from attributedBody
        ("Alex", "Running 10 min late", "text"),  # the SMS thread, same chat
        ("Alex", "[photo] The menu", "media"),
        ("Sam Rivera", "[sticker]", "media"),
        ("Alex", "Look: little-lantern.example", "text"),  # link preview left out
        ("Alex", "[document: Lease.pdf]", "media"),
    ]
    assert sam.messages[0].date == T0
    assert [f.ref for f in sam.files] == ["A1"] and sam.file_refs == {"A1", "A4"}
    assert sam.files[0].mime == "image/jpeg" and sam.files[0].caption == "The menu"

    crew = chats["Hiking crew"]
    assert crew.is_group
    assert [(m.sender, m.text) for m in crew.messages] == [
        ("Jordan Lee", "Trail at 8, parking lot B"),
        ("Alex", "I'll bring snacks"),
    ]


def test_without_contacts_people_show_as_numbers_and_the_id_hides_them(
    messages: FakeMessages,
) -> None:
    chats = by_title(read(messages))
    assert SAM in chats and chats[SAM].messages[1].sender == SAM
    key = chat_key(SAM)
    assert chats[SAM].chat_id == chat_id_for_key(key) and "555" not in chats[SAM].chat_id


def test_phone_numbers_match_in_any_format() -> None:
    assert phone_key("+1 (555) 000-1111") == phone_key("5550001111") == "5550001111"
    contacts = {"5550001111": "Sam Rivera", "lee@example.com": "Jordan Lee"}
    assert person("+15550001111", contacts) == "Sam Rivera"
    assert person("LEE@example.com", contacts) == "Jordan Lee"
    assert person("+15559999999", contacts) == "+15559999999"


def test_attributed_body_text_is_decoded() -> None:
    assert decode_attributed_body(archived("hello")) == "hello"
    long = "晚餐 " * 100
    assert decode_attributed_body(archived(long)) == long
    assert decode_attributed_body(b"garbage") == ""
    assert decode_attributed_body(None) == ""


def test_dates_in_nanoseconds_and_old_seconds() -> None:
    assert message_date(ns(0)) == T0
    assert message_date(int(T0.timestamp() - CORE_DATA_EPOCH)) == T0
    assert message_date(0) is None and message_date(None) is None


def test_a_new_message_changes_the_chat_fingerprint(messages: FakeMessages) -> None:
    before = by_title(read(messages))[SAM].fingerprint
    messages.add(1, 0, "See you there", 30)
    messages.db.commit()
    after = by_title(read(messages))
    assert after[SAM].fingerprint != before
    assert after["Hiking crew"].fingerprint == by_title(read(messages))["Hiking crew"].fingerprint


def test_attachments_cannot_leave_the_messages_folder(
    messages: FakeMessages, tmp_path: Path
) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    assert attachment_path(messages.root, str(outside)) is None
    assert attachment_path(messages.root, str(messages.root / ".." / "secret.txt")) is None
    assert attachment_path(messages.root, str(messages.photo)) == messages.photo.resolve()


def test_check_reports_counts_only(messages: FakeMessages) -> None:
    with snapshot(messages.root / "chat.db") as conn:
        report = check(conn, messages.root)
    assert report["readable"] and report["missing_columns"] == {}
    assert report["chat_rows"] == 4 and report["messages_text_only_in_attributed_body"] == 1
    assert report["attachments_on_disk"] == 1
    assert "Sam" not in json.dumps(report) and "555" not in json.dumps(report)


def test_a_missing_database_or_layout_is_explained(tmp_path: Path) -> None:
    with pytest.raises(MessagesError, match="no Messages database"):
        with snapshot(tmp_path / "chat.db"):
            pass
    sqlite3.connect(tmp_path / "chat.db").execute("CREATE TABLE other (x)").connection.close()
    with snapshot(tmp_path / "chat.db") as conn, pytest.raises(MessagesError, match="CHECK=1"):
        read_chats(conn, tmp_path, me="Alex")


# ----- to the server -----


class Server:
    """import-bundle in a thread, connected through pipes like the SSH session."""

    def __init__(self, settings: SyncSettings) -> None:
        to_server_r, to_server_w = os.pipe()
        from_server_r, from_server_w = os.pipe()
        self.stdin = os.fdopen(to_server_w, "wb")
        self.stdout = os.fdopen(from_server_r, "rb")
        src, out = os.fdopen(to_server_r, "rb"), os.fdopen(from_server_w, "wb")
        self.code: int | None = None

        def run() -> None:
            try:
                self.code = import_bundle(settings, src, out)
            finally:
                out.close()
                src.close()

        self.thread = threading.Thread(target=run)
        self.thread.start()


def test_imessage_chats_and_files_reach_the_server(messages: FakeMessages, tmp_path: Path) -> None:
    settings = SyncSettings(data_dir=tmp_path / "server", media_store="local")
    chats = read(messages, read_contacts(address_book(tmp_path)))
    state = load_state(tmp_path / "state.json")
    server = Server(settings)
    report = send(plan(chats, state), state, me="Alex", stdin=server.stdin, stdout=server.stdout)
    server.thread.join(timeout=30)

    assert server.code == 0 and report.error is None
    assert report.chats == 3 and report.files == 1
    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    overview = {c.title: c for c in index.overview()}
    assert overview["Sam Rivera"].app == "imessage" and overview["Sam Rivera"].messages == 7
    assert index.search(ChatQuery(text="Lantern", app="imessage")).total == 1
    index.close()
    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    found = media.search(MediaQuery(text="menu", source="chat"), sort="relevance", limit=5)
    assert found.total == 1 and found.hits[0].preview
    media.close()


def test_the_payload_names_the_app() -> None:
    from sift_agent.chats.model import ChatMessage
    from sift_agent.chats.whatsapp_db import WaChat

    chat = WaChat(
        key="k", chat_id="imessage-0123456789", title="Sam", is_group=False, app="imessage"
    )
    chat.messages.append(ChatMessage(T0, "Sam", "hi", "text"))
    parsed = parse_payload(json.loads(chat_payload(chat, me="Alex")))
    assert parsed["app"] == "imessage"


def test_the_preview_counts_without_names_or_sending(
    messages: FakeMessages, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from sift_agent.__main__ import main

    state = tmp_path / "state.json"
    args = [
        "collect-imessage",
        "--messages-dir",
        str(messages.root),
        "--address-book",
        str(tmp_path / "none"),
        "--state",
        str(state),
    ]
    assert main([*args, "--preview"]) == 0
    err = capsys.readouterr().err
    assert "Messages: 3 chats, 10 messages, 2 files (1 downloaded on this Mac)" in err
    assert "Contacts could not be read" in err
    assert "Sam" not in err and "555" not in err and not state.exists()
    assert main([*args, "--check"]) == 0
    assert json.loads(capsys.readouterr().out)["readable"]


@pytest.mark.skipif(not Path("/usr/bin/sips").exists(), reason="macOS only")
def test_the_mac_makes_a_jpeg_preview_for_iphone_photos(tmp_path: Path) -> None:
    from sift_agent.chats.collect import MAC_PREVIEW_PX, mac_preview

    photo = tmp_path / "IMG_0002.png"
    Image.new("RGB", (3000, 2000), "green").save(photo)
    preview = mac_preview(photo)
    assert preview.startswith(b"\xff\xd8")
    assert max(Image.open(io.BytesIO(preview)).size) == MAC_PREVIEW_PX
    assert mac_preview(tmp_path / "missing.heic") == b""
