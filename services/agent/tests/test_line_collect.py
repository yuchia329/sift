"""`make collect-line`: LINE's chats and files from a (made-up) Finder backup of an iPhone,
sent with the same bundle protocol as WhatsApp. The backup layout is the one the owner's real
backup showed (line_links.py): files named by the message's server id under `Message
Attachments/<chat id>/` and `Message Thumbnails/<chat id>/`."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sift_agent.__main__ import main
from sift_agent.chats.collect import load_state, plan, send
from sift_agent.chats.index import ChatIndex
from sift_agent.chats.line_backup import BackupError, find_backups
from sift_agent.chats.line_db import chat_id_for_key, chat_key, load_skip, open_backup
from sift_agent.media.index import MediaIndex, MediaQuery

from .media_samples import PDF
from .test_line_backup import PASSWORD, _make_backup, _make_encrypted_backup
from .test_whatsapp_collect import Server, jpeg, settings_for

BOB = "u0123456789abcdef0123456789abcdef"
AMY = "u1111111111111111111111111111111a"
CAROLS = "c00112233445566778899aabbccddeeff"
FRUIT = "c99999999999999999999999999999999"
OPEN = "m22222222222222222222222222222222"
CAROLS_NAME = "聖誕詩班 Carols"
FRUIT_NAME = "Fresh Fruit Market"
T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
PHOTO = jpeg("red")
THUMB = jpeg("blue", (120, 90))
PHOTO_2 = jpeg("green")
FRUIT_PHOTO = jpeg("orange")
M4A = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 100
APP = "AppDomain-jp.naver.line"
GROUP = "AppDomainGroup-group.com.linecorp.line"
STORE = "Library/Application Support/PrivateStore/P_u0123"


def ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def minutes(n: int) -> int:
    return ms(T0 + timedelta(minutes=n))


BASE_MESSAGES = [
    # (Z_PK, ZID, ZCHAT, ZCONTENTTYPE, ZTIMESTAMP, ZTEXT, ZSENDER); no sender: the owner
    (1, "7001", 1, 0, minutes(0), "Are you coming Saturday?", 1),
    (2, "7002", 1, 0, minutes(1), "OK!", None),
    (3, "7003", 1, 1, minutes(2), None, None),  # photo, full size
    (4, "7004", 1, 1, minutes(3), "x9Fq2", 1),  # photo, small copy only; metadata, not words
    (5, "7005", 1, 1, minutes(4), None, 1),  # photo, nothing kept
    (6, "7006", 1, 14, minutes(5), None, None),  # a file
    (7, "7007", 1, 3, minutes(6), None, 1),  # a voice message
    (8, "7008", 1, 7, minutes(7), None, 1),  # a sticker
    (9, "7009", 1, 6, minutes(8), None, 1),  # a call: left out
    (10, None, 1, 0, minutes(9), "聖誕快樂", 1),  # no server id
    (11, "8001", 2, 0, minutes(-60 * 24 * 30), "Carol practice list", 2),
    (12, "8002", 2, 2, minutes(-60 * 24 * 30 + 1), None, 2),  # video, preview only
    (13, "9001", 3, 1, minutes(0), None, 2),
    (14, "9002", 3, 0, minutes(1), "Mangoes today", 2),
    (15, "9501", 4, 0, minutes(0), "hello strangers", 2),
]
# Still in the write-ahead log when the backup was made: the newest messages.
WAL_MESSAGES = [
    (16, "8003", 2, 1, minutes(10), None, 2),
    (17, "8004", 2, 0, minutes(11), "Christmas carol this Friday", 2),
]


def messages_db(scratch: Path) -> tuple[bytes, bytes]:
    """LINE's message database and its write-ahead log, as a backup copies them."""
    path = scratch / "Line.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE ZCHAT (Z_PK INTEGER PRIMARY KEY, ZMID TEXT);
        CREATE TABLE ZMESSAGE (Z_PK INTEGER PRIMARY KEY, ZID TEXT, ZCHAT INTEGER,
          ZCONTENTTYPE INTEGER, ZTIMESTAMP INTEGER, ZTEXT TEXT, ZSENDER INTEGER);
        CREATE TABLE ZUSER (Z_PK INTEGER PRIMARY KEY, ZMID TEXT, ZNAME TEXT, ZCUSTOMNAME TEXT);
        CREATE TABLE ZGROUP (Z_PK INTEGER PRIMARY KEY, ZID TEXT, ZNAME TEXT);
        """
    )
    conn.executemany(
        "INSERT INTO ZCHAT VALUES (?, ?)", [(1, BOB), (2, CAROLS), (3, FRUIT), (4, OPEN)]
    )
    conn.executemany(
        "INSERT INTO ZUSER VALUES (?, ?, ?, ?)",
        [(1, BOB, "Bob Chen", "Bobby"), (2, AMY, "Amy Lin", None)],
    )
    conn.executemany(
        "INSERT INTO ZGROUP VALUES (?, ?, ?)", [(1, CAROLS, CAROLS_NAME), (2, FRUIT, FRUIT_NAME)]
    )
    conn.executemany("INSERT INTO ZMESSAGE VALUES (?, ?, ?, ?, ?, ?, ?)", BASE_MESSAGES)
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executemany("INSERT INTO ZMESSAGE VALUES (?, ?, ?, ?, ?, ?, ?)", WAL_MESSAGES)
    conn.commit()
    data = path.read_bytes()
    wal = Path(f"{path}-wal").read_bytes()
    conn.close()
    for leftover in scratch.glob("Line.sqlite*"):
        leftover.unlink()
    return data, wal


def files(scratch: Path) -> list[tuple[str, str, bytes]]:
    data, wal = messages_db(scratch)
    full = f"{STORE}/Message Attachments"
    small = f"{STORE}/Message Thumbnails"
    return [
        (GROUP, f"{STORE}/Messages/Line.sqlite", data),
        (GROUP, f"{STORE}/Messages/Line.sqlite-wal", wal),
        (APP, f"{full}/{BOB}/7003.jpg", PHOTO),
        (GROUP, f"{small}/{BOB}/7003.thumb", THUMB),
        (GROUP, f"{small}/{BOB}/7004.thumb", THUMB),
        (APP, f"{full}/{BOB}/7006_score.pdf", PDF),
        (APP, f"{full}/{BOB}/7007.mp4", M4A),
        (GROUP, f"{small}/{CAROLS}/8002.thumb", THUMB),
        (APP, f"{full}/{CAROLS}/8003.jpg", PHOTO_2),
        (APP, f"{full}/{FRUIT}/9001.jpg", FRUIT_PHOTO),
        (APP, f"{full}/{BOB}/9999.jpg", PHOTO),  # no such message
    ]


def line_id(mid: str) -> str:
    return chat_id_for_key(chat_key(mid))


@pytest.fixture(params=["plain", "encrypted"])
def backup_root(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    root = tmp_path / "Backup"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    make = _make_encrypted_backup if request.param == "encrypted" else _make_backup
    make(root, name="b1", date=datetime(2026, 12, 9), files=files(scratch))
    return root


def password_for(root: Path) -> str | None:
    return PASSWORD if find_backups(root)[0].encrypted else None


def read(root: Path, **kw: Any) -> tuple[dict[str, Any], dict[str, int]]:
    backup = find_backups(root)[0]
    with open_backup(backup, password_for(root)) as source:
        chats, left_out = source.read_chats(me="Alex", skip={line_id(FRUIT)}, **kw)
        by_id = {}
        for chat in chats:
            by_id[chat.chat_id] = {
                "chat": chat,
                "files": {f.ref: (f.name, f.mime, f.small_only, f.read()) for f in chat.files},
                "thumbnails": {f.ref: f.read_thumbnail() for f in chat.files},
            }
    return by_id, left_out


def test_chats_messages_and_files_are_read(backup_root: Path) -> None:
    chats, left_out = read(backup_root)

    assert left_out == {"skipped_chats": 1, "open_chats": 1}
    assert set(chats) == {line_id(BOB), line_id(CAROLS)}
    bob = chats[line_id(BOB)]["chat"]
    assert (bob.title, bob.is_group, bob.app) == ("Bobby", False, "line")
    assert [(m.sender, m.text, m.kind) for m in bob.messages] == [
        ("Bobby", "Are you coming Saturday?", "text"),
        ("Alex", "OK!", "text"),
        ("Alex", "[photo]", "media"),
        ("Bobby", "[photo]", "media"),
        ("Bobby", "[photo]", "media"),
        ("Alex", "[file: score.pdf]", "media"),
        ("Bobby", "[voice message]", "media"),
        ("Bobby", "[sticker]", "media"),
        ("Bobby", "聖誕快樂", "text"),
    ]
    assert bob.messages[2].date == T0 + timedelta(minutes=2)
    assert bob.file_refs == {"7003", "7004-small", "7006", "7007"}
    assert chats[line_id(BOB)]["files"] == {
        "7003": ("photo.jpg", "image/jpeg", False, PHOTO),
        "7004-small": ("photo (small copy).jpg", "image/jpeg", True, THUMB),
        "7006": ("score.pdf", "application/pdf", False, PDF),
        "7007": ("voice message.m4a", "audio/mp4", False, M4A),
    }
    assert chats[line_id(BOB)]["thumbnails"]["7003"] == THUMB  # sent with it, as for WhatsApp

    carols = chats[line_id(CAROLS)]["chat"]
    assert (carols.title, carols.is_group) == (CAROLS_NAME, True)
    assert [(m.sender, m.text) for m in carols.messages] == [
        ("Amy Lin", "Carol practice list"),
        ("Amy Lin", "[video]"),
        ("Amy Lin", "[photo]"),
        ("Amy Lin", "Christmas carol this Friday"),  # from the write-ahead log
    ]
    assert set(chats[line_id(CAROLS)]["files"]) == {"8002-small", "8003"}
    assert chats[line_id(CAROLS)]["files"]["8002-small"][0] == "video (preview).jpg"


def test_files_since_keeps_old_messages_but_not_their_files(backup_root: Path) -> None:
    chats, _ = read(backup_root, files_since=T0)
    carols = chats[line_id(CAROLS)]
    assert set(carols["files"]) == {"8003"}
    assert carols["chat"].file_refs == {"8002-small", "8003"}  # the server keeps what it has
    assert len(carols["chat"].messages) == 4


def test_open_chats_only_when_asked(backup_root: Path) -> None:
    chats, left_out = read(backup_root, open_chats=True)
    assert left_out["open_chats"] == 0 and line_id(OPEN) in chats


def test_a_wrong_password_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "Backup"
    (tmp_path / "s").mkdir()
    _make_encrypted_backup(root, name="b", date=datetime(2026, 12, 9), files=files(tmp_path / "s"))
    with pytest.raises(BackupError, match="wrong backup password"):
        with open_backup(find_backups(root)[0], "not it"):
            pass
    with pytest.raises(BackupError, match="password is needed"):
        with open_backup(find_backups(root)[0], None):
            pass


def test_chats_and_files_reach_the_server_without_the_skipped_chat(
    backup_root: Path, tmp_path: Path
) -> None:
    settings = settings_for(tmp_path)
    state = load_state(tmp_path / "state.json")
    backup = find_backups(backup_root)[0]
    with open_backup(backup, password_for(backup_root)) as source:
        chats, _ = source.read_chats(me="Alex", skip={line_id(FRUIT)})
        server = Server(settings)
        report = send(
            plan(chats, state), state, me="Alex", stdin=server.stdin, stdout=server.stdout
        )
        server.join()
        assert server.code == 0 and report.error is None
        assert report.chats == 2 and report.files == 6
        assert plan(chats, state) == []  # the next run sends nothing new

    index = ChatIndex.open_readonly(settings.chat_index_path)
    assert index is not None
    names = index.chat_names()
    index.close()
    assert names == {line_id(BOB): "Bobby", line_id(CAROLS): CAROLS_NAME}
    media = MediaIndex.open_readonly(settings.media_index_path)
    assert media is not None
    hits = media.search(MediaQuery(source="chat"), limit=20).hits
    media.close()
    assert {h.owner for h in hits} == {line_id(BOB), line_id(CAROLS)}
    assert len(hits) == 6
    raw = b"".join(p.read_bytes() for p in (tmp_path / "server").rglob("*") if p.is_file())
    assert FRUIT_NAME.encode() not in raw and b"Mangoes" not in raw
    assert FRUIT_PHOTO not in raw


def test_cli_skip_list_list_and_preview(
    backup_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSWORD)
    skip_file = tmp_path / "skip.json"
    base = [
        "collect-line",
        "--root",
        str(backup_root),
        "--skip-file",
        str(skip_file),
        "--state",
        str(tmp_path / "state.json"),
        "--host",
        "server",
        "--remote-command",
        "import-bundle",
    ]
    # nothing is sent before the owner has chosen what never to send
    assert main(base) == 1
    assert "LIST=1" in capsys.readouterr().err

    assert main([*base, "--list", "--find", "fruit"]) == 0
    out = capsys.readouterr().out
    assert line_id(FRUIT) in out and FRUIT_NAME in out and "Bobby" not in out

    assert main([*base, "--skip", "fruit market"]) == 2
    assert main([*base, "--skip", line_id(FRUIT)]) == 0
    assert load_skip(skip_file) == {line_id(FRUIT)}
    assert os.stat(skip_file).st_mode & 0o077 == 0
    capsys.readouterr()

    assert main([*base, "--list"]) == 0
    listed = capsys.readouterr().out
    assert f"{FRUIT_NAME}  [skipped]" in listed and "Bobby" in listed

    assert main([*base, "--preview"]) == 0
    captured = capsys.readouterr()
    assert "Left out: 1 chats on the skip list, 1 open chats" in captured.err
    assert "LINE: 2 chats, 13 messages, 6 files (6 in the backup)" in captured.err
    for private in ("Bobby", CAROLS_NAME, FRUIT_NAME, "Saturday", PASSWORD):
        assert private not in captured.out + captured.err

    assert main([*base, "--unskip", line_id(FRUIT)]) == 0
    assert load_skip(skip_file) == set()
