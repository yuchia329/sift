"""WhatsApp for Mac collection: reading a (fictional) ChatStorage.sqlite and the bundle
protocol between the Mac and import-bundle on the server."""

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

from sift_agent import chatcli
from sift_agent.chats.bundle import BundleError, import_bundle, read_record, write_record
from sift_agent.chats.collect import load_state, plan, save_state, send
from sift_agent.chats.index import ChatIndex
from sift_agent.chats.whatsapp_db import (
    CORE_DATA_EPOCH,
    WhatsAppError,
    chat_id_for_key,
    chat_key,
    check,
    read_chats,
    snapshot,
)
from sift_agent.config import SyncSettings
from sift_agent.media.index import MediaIndex, MediaQuery

from .media_samples import PDF

SAM = "15550001111@s.whatsapp.net"
LEE = "15550002222@s.whatsapp.net"
GROUP = "120363000000000001@g.us"
T0 = datetime(2026, 3, 14, 18, 30, tzinfo=UTC)

SCHEMA = """
CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY, ZCONTACTJID TEXT, ZPARTNERNAME TEXT,
  ZSESSIONTYPE INTEGER, ZREMOVED INTEGER, ZLASTMESSAGEDATE REAL);
CREATE TABLE ZWAMESSAGE (Z_PK INTEGER PRIMARY KEY, ZCHATSESSION INTEGER, ZMESSAGEDATE REAL,
  ZISFROMME INTEGER, ZTEXT TEXT, ZMESSAGETYPE INTEGER, ZSTANZAID TEXT, ZGROUPMEMBER INTEGER,
  ZMEDIAITEM INTEGER, ZFROMJID TEXT);
CREATE TABLE ZWAGROUPMEMBER (Z_PK INTEGER PRIMARY KEY, ZMEMBERJID TEXT, ZCONTACTNAME TEXT,
  ZFIRSTNAME TEXT, ZCHATSESSION INTEGER);
CREATE TABLE ZWAMEDIAITEM (Z_PK INTEGER PRIMARY KEY, ZMESSAGE INTEGER, ZMEDIALOCALPATH TEXT,
  ZTITLE TEXT, ZFILESIZE INTEGER, ZTHUMBNAILLOCALPATH TEXT);
CREATE TABLE ZWAPROFILEPUSHNAME (Z_PK INTEGER PRIMARY KEY, ZJID TEXT, ZPUSHNAME TEXT);
"""


def jpeg(color: str = "red", size: tuple[int, int] = (800, 600)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


def core_date(minutes: int) -> float:
    return T0.timestamp() + minutes * 60 - CORE_DATA_EPOCH


class FakeWhatsApp:
    """A WhatsApp for Mac folder with a ChatStorage.sqlite and downloaded media."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "Message" / "Media").mkdir(parents=True)
        self.db = root / "ChatStorage.sqlite"
        conn = sqlite3.connect(self.db)
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO ZWACHATSESSION VALUES (?, ?, ?, ?, 0, 0)",
            [
                (1, SAM, "Sam Rivera", 0),
                (2, GROUP, "Hiking club", 1),
                (3, "status@broadcast", "", 3),
                (4, LEE, "", 0),  # no name: falls back to the push name or number
            ],
        )
        conn.executemany(
            "INSERT INTO ZWAGROUPMEMBER VALUES (?, ?, ?, ?, 2)",
            [(1, SAM, "Sam Rivera", "Sam"), (2, LEE, None, None)],
        )
        conn.execute("INSERT INTO ZWAPROFILEPUSHNAME VALUES (1, ?, 'Lee')", (LEE,))
        conn.commit()
        conn.close()
        self.pk = 0
        self.media_pk = 0
        self.message(1, "Are you coming Saturday?", minutes=0)
        self.message(1, "Yes! Bringing the map", minutes=2, mine=True)
        self.file(1, "photo.jpg", jpeg(), kind=1, caption="Trailhead parking", minutes=3)
        self.file(1, "lease.pdf", PDF, kind=8, title="Lease 2026.pdf", minutes=4, mine=True)
        self.message(1, "", minutes=5, kind=15)  # sticker
        self.message(1, "", minutes=6, kind=6)  # group event: skipped
        self.message(1, "", minutes=7, kind=14)  # deleted: skipped
        self.file(1, "missing.jpg", None, kind=1, minutes=8)  # not downloaded
        self.message(2, "Meet at 8", minutes=10, member=1)
        self.message(2, "On my way", minutes=11, member=2, from_jid=LEE)
        self.message(3, "status text", minutes=12)
        self.message(4, "hello", minutes=13)

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db)

    def message(
        self,
        session: int,
        text: str,
        *,
        minutes: int,
        mine: bool = False,
        kind: int = 0,
        member: int | None = None,
        from_jid: str | None = None,
        media: int | None = None,
    ) -> str:
        self.pk += 1
        stanza = f"3EB0{self.pk:04d}"
        conn = self.connect()
        conn.execute(
            "INSERT INTO ZWAMESSAGE VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.pk,
                session,
                core_date(minutes),
                int(mine),
                text or None,
                kind,
                stanza,
                member,
                media,
                from_jid,
            ),
        )
        conn.commit()
        conn.close()
        return stanza

    def file(
        self,
        session: int,
        name: str,
        data: bytes | None,
        *,
        kind: int,
        minutes: int,
        caption: str = "",
        title: str = "",
        mine: bool = False,
    ) -> str:
        self.media_pk += 1
        local = f"Media/{SAM}/a/b/{name}"
        if data is not None:
            path = self.root / "Message" / local
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        conn = self.connect()
        conn.execute(
            "INSERT INTO ZWAMEDIAITEM VALUES (?, ?, ?, ?, ?, NULL)",
            (self.media_pk, self.pk + 1, local, title or caption or None, len(data or b"")),
        )
        conn.commit()
        conn.close()
        return self.message(session, "", minutes=minutes, kind=kind, media=self.media_pk, mine=mine)

    def delete_message(self, stanza: str) -> None:
        conn = self.connect()
        conn.execute("DELETE FROM ZWAMESSAGE WHERE ZSTANZAID = ?", (stanza,))
        conn.commit()
        conn.close()


@pytest.fixture
def whatsapp(tmp_path: Path) -> FakeWhatsApp:
    return FakeWhatsApp(tmp_path / "wa")


def collect(whatsapp: FakeWhatsApp) -> list[Any]:
    with snapshot(whatsapp.db) as conn:
        return read_chats(conn, whatsapp.root, me="Alex")


# ----- reading the database -----


def test_chats_messages_senders_and_files_are_read(whatsapp: FakeWhatsApp) -> None:
    chats = {c.title: c for c in collect(whatsapp)}

    assert set(chats) == {"Sam Rivera", "Hiking club", "Lee"}  # no status updates
    sam = chats["Sam Rivera"]
    assert not sam.is_group and sam.chat_id == chat_id_for_key(chat_key(SAM))
    assert [(m.sender, m.kind) for m in sam.messages] == [
        ("Sam Rivera", "text"),
        ("Alex", "text"),
        ("Sam Rivera", "media"),
        ("Alex", "media"),
        ("Sam Rivera", "media"),  # sticker
        ("Sam Rivera", "media"),  # the photo not downloaded
    ]
    assert sam.messages[2].text == "[photo] Trailhead parking"
    assert sam.messages[3].text == "[document: Lease 2026.pdf]"
    assert sam.messages[0].date == T0
    assert [(f.name, f.caption, f.mime) for f in sam.files] == [
        ("photo.jpg", "Trailhead parking", "image/jpeg"),
        ("Lease 2026.pdf", "", "application/pdf"),
    ]
    assert len(sam.file_refs) == 3  # the missing one too: it is not deleted on the server

    group = chats["Hiking club"]
    assert group.is_group
    assert [m.sender for m in group.messages] == ["Sam Rivera", "~Lee"]


def test_the_chat_id_hides_the_phone_number(whatsapp: FakeWhatsApp) -> None:
    for chat in collect(whatsapp):
        assert chatcli.CHAT_ID.fullmatch(chat.chat_id)
        assert "1555" not in chat.chat_id and "1555" not in chat.key


def test_check_reports_counts_and_the_layout_only(whatsapp: FakeWhatsApp) -> None:
    with snapshot(whatsapp.db) as conn:
        report = check(conn, whatsapp.root)

    assert report["readable"] and report["missing_columns"] == {}
    assert report["zwamessage_rows"] == 12
    assert report["media_files_on_disk"] == 2 and report["media_files_not_downloaded"] == 1
    text = json.dumps(report)
    for private in ("Sam", "Lee", "Hiking", "1555", "Trailhead"):
        assert private not in text


def test_an_unknown_layout_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wa"
    root.mkdir()
    conn = sqlite3.connect(root / "ChatStorage.sqlite")
    conn.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY)")
    conn.close()
    with snapshot(root / "ChatStorage.sqlite") as snap, pytest.raises(WhatsAppError):
        read_chats(snap, root, me="Alex")
    with pytest.raises(WhatsAppError):
        with snapshot(root / "absent.sqlite"):
            pass


def test_media_paths_cannot_leave_the_whatsapp_folder(
    whatsapp: FakeWhatsApp, tmp_path: Path
) -> None:
    (tmp_path / "secret.jpg").write_bytes(jpeg())
    whatsapp.media_pk += 1
    conn = whatsapp.connect()
    conn.execute(
        "INSERT INTO ZWAMEDIAITEM VALUES (?, 0, '../../secret.jpg', NULL, 1, NULL)",
        (whatsapp.media_pk,),
    )
    conn.commit()
    conn.close()
    whatsapp.message(1, "", minutes=30, kind=1, media=whatsapp.media_pk)

    sam = next(c for c in collect(whatsapp) if c.title == "Sam Rivera")
    assert all("secret" not in str(f.path) for f in sam.files)


# ----- the bundle between the Mac and the server -----


def settings_for(tmp_path: Path, *, store: str = "local") -> SyncSettings:
    values: dict[str, Any] = {"data_dir": tmp_path / "server"}
    if store != "off":
        values |= {"media_store": store}
    return SyncSettings(**values)


class Server:
    """import-bundle in a thread, connected through pipes like the SSH session."""

    def __init__(self, settings: SyncSettings) -> None:
        to_server_r, to_server_w = os.pipe()
        from_server_r, from_server_w = os.pipe()
        self.stdin = os.fdopen(to_server_w, "wb")
        self.stdout = os.fdopen(from_server_r, "rb")
        self._src = os.fdopen(to_server_r, "rb")
        self._out = os.fdopen(from_server_w, "wb")
        self.code: int | None = None

        def run() -> None:
            try:
                self.code = import_bundle(settings, self._src, self._out)
            finally:
                self._out.close()
                self._src.close()

        self.thread = threading.Thread(target=run)
        self.thread.start()

    def join(self) -> None:
        self.thread.join(timeout=30)


def run_collect(whatsapp: FakeWhatsApp, settings: SyncSettings, state: dict[str, Any], **kw: Any):
    chats = collect(whatsapp)
    planned = plan(chats, state, everything=kw.pop("everything", False))
    server = Server(settings)
    report = send(planned, state, me="Alex", stdin=server.stdin, stdout=server.stdout, **kw)
    server.join()
    return planned, report, server.code


def test_chats_and_files_reach_the_server_once(whatsapp: FakeWhatsApp, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")

    planned, report, code = run_collect(whatsapp, settings, state)

    assert code == 0 and report.error is None and report.store == "local"
    assert report.chats == 3 and report.files == 2
    assert report.server["new_files"] == 2
    chats = ChatIndex.open_readonly(settings.chat_index_path)
    assert chats is not None
    overview = {c.title: c for c in chats.overview()}
    chats.close()
    assert overview["Sam Rivera"].messages == 6 and overview["Sam Rivera"].me == "Alex"
    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    found = media.search(MediaQuery(text="Trailhead", source="chat"), sort="relevance", limit=5)
    assert found.total == 1 and found.hits[0].title == "Sam Rivera"
    assert found.hits[0].stored and found.hits[0].preview
    assert media.search(MediaQuery(text="lease"), sort="relevance", limit=5).total == 1
    media.close()

    save_state(tmp_path / "state.json", state)
    state = load_state(tmp_path / "state.json")
    assert plan(collect(whatsapp), state) == []  # nothing new: nothing to send
    assert "1555" not in (tmp_path / "state.json").read_text()


def test_a_new_message_resends_only_its_chat(whatsapp: FakeWhatsApp, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    run_collect(whatsapp, settings, state)

    whatsapp.message(2, "Running late", minutes=60, member=1)
    planned, report, code = run_collect(whatsapp, settings, state)

    assert code == 0
    assert [p.chat.title for p in planned] == ["Hiking club"]
    assert report.chats == 1 and report.files == 0


def test_a_deleted_message_takes_its_file_off_the_server(
    whatsapp: FakeWhatsApp, tmp_path: Path
) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    run_collect(whatsapp, settings, state)
    photo = next(f for c in collect(whatsapp) for f in c.files if f.name == "photo.jpg")

    whatsapp.delete_message(photo.ref)
    _, report, code = run_collect(whatsapp, settings, state)

    assert code == 0 and report.server["forgotten"] == 1 and report.server["removed_files"] == 1
    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    assert media.search(MediaQuery(text="Trailhead"), sort="relevance", limit=5).total == 0
    media.close()


def test_with_storage_off_files_wait_for_a_later_run(
    whatsapp: FakeWhatsApp, tmp_path: Path
) -> None:
    state = load_state(tmp_path / "state.json")
    _, report, code = run_collect(whatsapp, settings_for(tmp_path, store="off"), state)

    assert code == 0 and report.store == "off" and report.chats == 3 and report.files == 0
    planned = plan(collect(whatsapp), state)
    assert sum(len(p.files) for p in planned) == 2 and not any(p.send_chat for p in planned)

    _, report, code = run_collect(whatsapp, settings_for(tmp_path), state)
    assert code == 0 and report.files == 2 and report.chats == 0


class CutAfter:
    """The Mac's end of the pipe, dropping the connection after some records."""

    def __init__(self, real: Any, records: int) -> None:
        self.real, self.left = real, records

    def write(self, data: bytes) -> int:
        if data.startswith(b'{"t"'):
            self.left -= 1
            if self.left < 0:
                self.real.close()
                raise BrokenPipeError
        return self.real.write(data)

    def flush(self) -> None:
        if not self.real.closed:
            self.real.flush()

    def close(self) -> None:
        self.real.close()


def test_an_interrupted_run_keeps_what_the_server_acknowledged(
    whatsapp: FakeWhatsApp, tmp_path: Path
) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    planned = plan(collect(whatsapp), state)
    assert [p.chat.title for p in planned][0] == "Sam Rivera"
    server = Server(settings)

    # Sam's chat and both files get through; the connection drops before the rest.
    report = send(planned, state, me="Alex", stdin=CutAfter(server.stdin, 3), stdout=server.stdout)
    server.join()

    assert server.code == 1 and report.error
    again = plan(collect(whatsapp), state)
    assert [p.chat.title for p in again] == ["Hiking club", "Lee"]

    _, report, code = run_collect(whatsapp, settings, state)
    assert code == 0 and report.chats == 2 and report.files == 0


@pytest.mark.parametrize(
    ("header", "blocks", "problem"),
    [
        ({"t": "chat", "chat": "Bad Id"}, [b"{}"], "bad chat id"),
        ({"t": "chat", "chat": "whatsapp-x"}, [b"not json"], "not a parsed chat"),
        ({"t": "mystery"}, [], "unknown record type"),
        (
            {"t": "file", "chat": "whatsapp-x", "ref": "r1", "sha256": "0" * 64, "date": 1},
            [b"data"],
            "never imported",
        ),
    ],
)
def test_the_server_checks_every_record(
    tmp_path: Path, header: dict[str, Any], blocks: list[bytes], problem: str
) -> None:
    stream = io.BytesIO()
    write_record(stream, header, *blocks)
    write_record(stream, {"t": "end"})
    stream.seek(0)
    out = io.BytesIO()

    assert import_bundle(settings_for(tmp_path), stream, out) == 1
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert lines[-2]["t"] == "error" and problem in lines[-2]["error"]


def test_a_file_must_match_its_hash(whatsapp: FakeWhatsApp, tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    run_collect(whatsapp, settings, load_state(tmp_path / "state.json"))
    sam_id = chat_id_for_key(chat_key(SAM))
    stream = io.BytesIO()
    header = {"t": "file", "chat": sam_id, "ref": "r9", "sha256": "0" * 64, "date": 1}
    write_record(stream, header, jpeg(), b"")
    write_record(stream, {"t": "end"})
    stream.seek(0)
    out = io.BytesIO()

    assert import_bundle(settings, stream, out) == 1
    assert b"does not match its hash" in out.getvalue()


def test_framing_refuses_oversized_and_cut_records() -> None:
    stream = io.BytesIO()
    write_record(stream, {"t": "chat"}, b"x" * 10)
    stream.seek(0)
    with pytest.raises(BundleError):
        read_record(stream, lambda h: [5])
    with pytest.raises(BundleError):
        read_record(io.BytesIO(b'{"t":"chat","sizes":[10]}\nshort'), lambda h: [100])
    assert read_record(io.BytesIO(b""), lambda h: []) is None


def test_removing_a_chat_forgets_its_files(
    whatsapp: FakeWhatsApp, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = settings_for(tmp_path)
    run_collect(whatsapp, settings, load_state(tmp_path / "state.json"))
    sam_id = chat_id_for_key(chat_key(SAM))

    assert (
        chatcli._remove(settings.chat_index_path, sam_id, assume_yes=True, settings=settings) == 0
    )
    assert "2 files" in capsys.readouterr().out
    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    assert media.overview() == []
    media.close()


def test_the_preview_counts_without_names_or_sending(
    whatsapp: FakeWhatsApp, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from sift_agent.__main__ import main

    state = tmp_path / "state.json"
    args = ["collect-whatsapp", "--container", str(whatsapp.root), "--state", str(state)]

    assert main([*args, "--preview"]) == 0
    err = capsys.readouterr().err
    assert "3 chats, 9 messages, 3 files (2 downloaded on this Mac)" in err
    assert "3 new or changed chats, 2 files" in err
    assert "Sam" not in err and not state.exists()
    assert main([*args, "--check"]) == 0
    assert json.loads(capsys.readouterr().out)["readable"]
