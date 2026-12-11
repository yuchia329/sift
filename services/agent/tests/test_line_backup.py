"""The LINE backup check, on made-up Finder backups: layout only, never names or content.

The encrypted backup is built here with the same format the reader expects (keybag, wrapped
class keys, AES-CBC files), so these tests prove the two sides agree; the real format comes
from Apple's iOS Security Guide and the iphone-dataprotection work.
"""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.keywrap import aes_key_wrap

from sift_agent.__main__ import main
from sift_agent.chats.ios_backup import (
    BackupCryptoError,
    BackupKeys,
    WrongPassword,
    decrypt,
    file_info,
    parse_keybag,
    password_key,
)
from sift_agent.chats.line_backup import (
    BackupError,
    check,
    find_backups,
    mask_part,
    masked_folder,
    sniff,
)
from sift_agent.chats.line_links import (
    MediaFile,
    Messages,
    media_file,
    message_id,
    name_shape,
    timestamp,
)

CHAT_NAME = "聖誕詩班"
MID = "u0123456789abcdef0123456789abcdef"
OTHER_MID = "c00112233445566778899aabbccddeeff"
SECRET_TEXT = "meet at the corner of Elm and 5th"
PASSWORD = "correct horse battery"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 100
STORE = f"Library/Application Support/PrivateStore/P_{MID}"
# server message ids: a text, three photos (full size, thumbnail only, nothing), a video
TEXT_ID, PHOTO_FULL, PHOTO_THUMB, PHOTO_NONE, VIDEO = (
    "600000000000000001",
    "600000000000000002",
    "600000000000000003",
    "600000000000000004",
    "600000000000000005",
)
LINE_GROUP = "AppDomainGroup-group.com.linecorp.line"


def _talk_db(scratch: Path) -> bytes:
    db = scratch / "talk.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ZCHAT (Z_PK INTEGER, ZMID TEXT)")
    conn.executemany("INSERT INTO ZCHAT VALUES (?, ?)", [(1, MID), (2, OTHER_MID)])
    conn.execute(
        "CREATE TABLE ZMESSAGE (Z_PK INTEGER, ZID TEXT, ZCHAT INTEGER, ZCONTENTTYPE INTEGER,"
        " ZTIMESTAMP INTEGER, ZTEXT TEXT, ZSENDER INTEGER)"
    )
    # ZSENDER points at ZUSER; LINE leaves it empty for the owner's own messages
    conn.executemany(
        "INSERT INTO ZMESSAGE VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (1, TEXT_ID, 1, 0, 1700000000000, SECRET_TEXT, 1),
            (2, PHOTO_FULL, 1, 1, 1700000100000, None, None),
            (3, PHOTO_THUMB, 1, 1, 1600000000000, None, 1),
            (4, PHOTO_NONE, 1, 1, 1700000300000, "x9Fq2", None),
            (5, VIDEO, 2, 2, 1700000400000, None, 1),
            (6, None, 2, 0, 1700000500000, "聖誕快樂", None),
        ],
    )
    conn.execute("CREATE TABLE ZUSER (Z_PK INTEGER, ZMID TEXT, ZNAME TEXT, ZCUSTOMNAME TEXT)")
    conn.execute("INSERT INTO ZUSER VALUES (1, ?, 'Bob Chen', 'Bobby')", (MID,))
    conn.execute("CREATE TABLE ZGROUP (Z_PK INTEGER, ZID TEXT, ZNAME TEXT)")
    conn.execute("INSERT INTO ZGROUP VALUES (1, ?, ?)", (OTHER_MID, CHAT_NAME))
    conn.execute("CREATE TABLE Z_1MEMBERS (Z_1CHATS INTEGER, Z_12MEMBERS INTEGER)")
    conn.execute("INSERT INTO Z_1MEMBERS VALUES (2, 1)")
    conn.execute(f'CREATE TABLE "{CHAT_NAME}" (x)')
    conn.execute('CREATE TABLE "Bob\'s chat" (x)')
    conn.commit()
    conn.close()
    data = db.read_bytes()
    db.unlink()
    return data


def _files(scratch: Path) -> list[tuple[str, str, bytes]]:
    attachments = f"{STORE}/Message Attachments"
    thumbnails = f"{STORE}/Message Thumbnails"
    return [
        (LINE_GROUP, f"{STORE}/Messages/talk.sqlite", _talk_db(scratch)),
        ("AppDomain-jp.naver.line", "Documents/broken.db", b"not sqlite at all"),
        ("AppDomain-com.other.app", "Documents/x.jpg", JPEG),
        (LINE_GROUP, f"{attachments}/{MID}/{PHOTO_FULL}", JPEG),
        (LINE_GROUP, f"{thumbnails}/{MID}/{PHOTO_FULL}.thumb", JPEG),
        (LINE_GROUP, f"{thumbnails}/{MID}/{PHOTO_THUMB}.thumb", JPEG),
        (LINE_GROUP, f"{attachments}/{OTHER_MID}/{VIDEO}", MP4),
        (LINE_GROUP, f"{attachments}/{MID}/{VIDEO}", MP4),  # filed under the wrong chat
        (LINE_GROUP, f"{attachments}/{MID}/999999999", JPEG),  # no such message
        (LINE_GROUP, f"{attachments}/{MID}/Alex holiday.pdf", b"%PDF-1.4"),
    ]


def _plists(backup: Path, date: datetime, manifest: dict) -> None:
    backup.mkdir(parents=True)
    (backup / "Info.plist").write_bytes(
        plistlib.dumps(
            {"Last Backup Date": date, "Product Version": "18.7.8", "Device Name": "Alex's iPhone"}
        )
    )
    (backup / "Manifest.plist").write_bytes(plistlib.dumps(manifest))


def _manifest_db(rows: list[tuple[str, str, str, int, bytes | None]]) -> bytes:
    path = Path(os.environ.get("TMPDIR", "/tmp")) / f"manifest-{os.getpid()}-{len(rows)}.db"
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT,"
        " flags INTEGER, file BLOB)"
    )
    conn.executemany("INSERT INTO Files VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    data = path.read_bytes()
    path.unlink()
    return data


def _store(backup: Path, domain: str, relative: str, data: bytes) -> str:
    file_id = hashlib.sha1(f"{domain}-{relative}".encode()).hexdigest()
    (backup / file_id[:2]).mkdir(exist_ok=True)
    (backup / file_id[:2] / file_id).write_bytes(data)
    return file_id


def _make_backup(
    root: Path, *, name: str, date: datetime, files: list[tuple[str, str, bytes]] | None = None
) -> Path:
    backup = root / name
    _plists(backup, date, {"IsEncrypted": False})
    files = _files(root.parent) if files is None else files
    rows = [(_store(backup, d, r, data), d, r, 1, None) for d, r, data in files]
    rows.append(("dirid", LINE_GROUP, "Library", 2, None))
    (backup / "Manifest.db").write_bytes(_manifest_db(rows))
    return backup


# ----- an encrypted backup, written the way iOS writes one -----


def _record(tag: str, value: bytes | int) -> bytes:
    raw = value if isinstance(value, bytes) else value.to_bytes(4, "big")
    return tag.encode() + len(raw).to_bytes(4, "big") + raw


def _encrypt(key: bytes, data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    encryptor = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).encryptor()
    return encryptor.update(data + bytes([pad]) * pad) + encryptor.finalize()


def _file_blob(class_keys: dict[int, bytes], file_key: bytes, size: int) -> bytes:
    wrapped = (3).to_bytes(4, "little") + aes_key_wrap(class_keys[3], file_key)
    archive = {
        "$version": 100000,
        "$archiver": "NSKeyedArchiver",
        "$top": {"root": plistlib.UID(1)},
        "$objects": [
            "$null",
            {
                "$class": plistlib.UID(3),
                "EncryptionKey": plistlib.UID(2),
                "ProtectionClass": 3,
                "Size": size,
            },
            {"NS.data": wrapped, "$class": plistlib.UID(4)},
            {"$classname": "MBFile"},
            {"$classname": "NSMutableData"},
        ],
    }
    return plistlib.dumps(archive, fmt=plistlib.FMT_BINARY)


def _make_encrypted_backup(
    root: Path, *, name: str, date: datetime, files: list[tuple[str, str, bytes]] | None = None
) -> Path:
    attributes = {"SALT": os.urandom(20), "ITER": 3, "DPSL": os.urandom(20), "DPIC": 5}
    key = password_key(attributes, PASSWORD.encode())
    class_keys = {3: os.urandom(32), 4: os.urandom(32)}
    keybag = (
        _record("VERS", 4)
        + _record("TYPE", 1)
        + _record("UUID", os.urandom(16))
        + _record("WRAP", 0)
        + _record("SALT", attributes["SALT"])
        + _record("ITER", attributes["ITER"])
        + _record("DPWT", 1)
        + _record("DPIC", attributes["DPIC"])
        + _record("DPSL", attributes["DPSL"])
    )
    for protection_class, class_key in class_keys.items():
        keybag += (
            _record("UUID", os.urandom(16))
            + _record("CLAS", protection_class)
            + _record("WRAP", 2)
            + _record("KTYP", 0)
            + _record("WPKY", aes_key_wrap(key, class_key))
        )
    # a device-bound key the password cannot unwrap: skipped, not an error
    keybag += _record("UUID", os.urandom(16)) + _record("CLAS", 11) + _record("WRAP", 1)
    keybag += _record("WPKY", os.urandom(40))
    manifest_key = os.urandom(32)
    backup = root / name
    _plists(
        backup,
        date,
        {
            "IsEncrypted": True,
            "BackupKeyBag": keybag,
            "ManifestKey": (4).to_bytes(4, "little") + aes_key_wrap(class_keys[4], manifest_key),
        },
    )
    rows = []
    for domain, relative, data in _files(root.parent) if files is None else files:
        file_key = os.urandom(32)
        file_id = _store(backup, domain, relative, _encrypt(file_key, data))
        rows.append((file_id, domain, relative, 1, _file_blob(class_keys, file_key, len(data))))
    (backup / "Manifest.db").write_bytes(_encrypt(manifest_key, _manifest_db(rows)))
    return backup


def _assert_layout(report: dict) -> None:
    out = json.dumps(report, ensure_ascii=False)
    private = (CHAT_NAME, MID, OTHER_MID, SECRET_TEXT, "聖誕快樂", "Alex", "Bob", "talk.sqlite")
    for value in (*private, "broken", PASSWORD, PHOTO_FULL, VIDEO, "999999999"):
        assert value not in out
    assert report["files"] == 9
    assert report["kinds"]["jpeg"]["files"] == 4
    assert report["kinds"]["jpeg"]["mb"] == round(4 * len(JPEG) / 1_000_000, 1)
    assert set(report["line_domains"]) == {LINE_GROUP, "AppDomain-jp.naver.line"}
    folders = {f["folder"]: f for f in report["folders"]}
    store = "group.com.linecorp.line:Library/Application Support/PrivateStore/<id>"
    assert folders[f"{store}/Message Attachments/<id>"]["files"] == 5
    readable = [d for d in report["databases"] if d["readable"]]
    assert len(readable) == 1
    tables = readable[0]["tables"]
    assert tables["ZMESSAGE"]["rows"] == 6
    assert sorted(t for t in tables if not t.startswith("Z")) == ["<name>", "<name>#7"]
    _assert_links(report["links"])


def _assert_links(links: dict) -> None:
    assert links["message_databases"] == 1
    assert links["chats"] == 2
    assert links["messages"] == 6
    assert links["messages_without_id"] == 1
    assert links["text_column_types"] == {"null": 3, "text": 3}
    assert links["texts_that_look_like_words"] == 2
    assert links["timestamp_units"] == {"milliseconds since 1970": 6}
    assert links["years"] == {"2020": 1, "2023": 5}
    attachments = links["attachments"]
    assert attachments["files"] == 5
    assert attachments["chat_folders"] == 2
    assert attachments["chat_folders_that_are_chat_ids"] == 2
    assert attachments["chat_folder_shapes"] == {"line id": 2}
    assert attachments["name_shapes"] == {"N18": 3, "N9": 1, "A4 A7.pdf": 1}
    assert attachments["files_by_link"] == {
        "message in the same chat": 2,
        "message in another chat": 1,
        "no message with that id": 1,
        "name has no id": 1,
    }
    assert attachments["by_kind"]["video (mp4/mov)"] == {
        "message in the same chat": 1,
        "message in another chat": 1,
    }
    thumbnails = links["thumbnails"]
    assert thumbnails["name_shapes"] == {"N18.thumb": 2}
    assert thumbnails["files_by_link"] == {"message in the same chat": 2}
    assert links["media_messages_by_content_type"] == {
        "1": {"messages": 3, "full size": 1, "thumbnail only": 1, "no file": 1},
        "2": {"messages": 1, "full size": 1},
    }
    assert links["chats_with_most_photo_messages"] == [
        {
            "rank": 1,
            "photo messages": 3,
            "full size": 1,
            "thumbnail only": 1,
            "no file": 1,
            "years": "2020-2023",
        }
    ]


def test_check_reports_layout_without_names_or_content(tmp_path: Path) -> None:
    root = tmp_path / "Backup"
    _make_backup(root, name="00008110-001A2B3C4D5E6F70", date=datetime(2026, 12, 9, 10, 0))
    _make_encrypted_backup(root, name="olderphone", date=datetime(2025, 1, 1))
    backups = find_backups(root)
    assert [b.encrypted for b in backups] == [False, True]
    report = check(backups[0])
    assert "00008110" not in json.dumps(report)
    _assert_layout(report)


def test_encrypted_backup_with_password(tmp_path: Path) -> None:
    root = tmp_path / "Backup"
    _make_encrypted_backup(root, name="enc", date=datetime(2026, 12, 9))
    backup = find_backups(root)[0]
    report = check(backup, PASSWORD)
    assert report["encrypted"] is True
    _assert_layout(report)
    assert "files_not_decrypted" not in report


def test_encrypted_backup_without_or_with_wrong_password(tmp_path: Path) -> None:
    root = tmp_path / "Backup"
    _make_encrypted_backup(root, name="enc", date=datetime(2026, 12, 9))
    backup = find_backups(root)[0]
    report = check(backup)
    assert report["encrypted"] is True and "files" not in report
    with pytest.raises(BackupError, match="wrong backup password"):
        check(backup, "not the password")


def test_cli_asks_for_password_and_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Backup"
    _make_encrypted_backup(root, name="a", date=datetime(2026, 12, 9))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSWORD)
    assert main(["line-backup-check", "--root", str(root)]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["backups"] == [
        {"backup": 1, "date": "2026-12-09T00:00", "ios": "18.7.8", "encrypted": True}
    ]
    assert report["files"] == 9
    assert PASSWORD not in captured.out + captured.err
    assert main(["line-backup-check", "--root", str(root), "--names"]) == 0
    named = json.loads(capsys.readouterr().out)
    assert named == {
        "chats_with_most_photo_messages": [
            {
                "rank": 1,
                "type": "one-to-one",
                "name": "Bobby",
                "members": None,
                "photo messages": 3,
                "full size": 1,
                "thumbnail only": 1,
                "no file": 1,
                "years": "2020-2023",
            }
        ]
    }
    assert main(["line-backup-check", "--root", str(root), "--last", "3"]) == 1
    assert "--last needs --names" in capsys.readouterr().err
    assert main(["line-backup-check", "--root", str(root), "--names", "--last", "3"]) == 0
    out = capsys.readouterr().out
    tail = out[out.index("newest messages") :].splitlines()

    def at(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")

    assert tail == [
        "newest messages of chat #1: Bobby (one-to-one)",
        f"{at(1700000000000)}  Bobby: {SECRET_TEXT}",
        f"{at(1700000100000)}  you: [photo] (file in backup)",
        f"{at(1700000300000)}  you: [photo] (no file)",
    ]
    named_args = ["line-backup-check", "--root", str(root), "--names", "--last", "3"]
    assert main([*named_args, "--chat", "9"]) == 0
    assert "no chat #9" in capsys.readouterr().out
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "wrong")
    assert main(["line-backup-check", "--root", str(root)]) == 1
    assert "wrong backup password" in capsys.readouterr().err
    assert main(["line-backup-check", "--root", str(root), "--backup", "2"]) == 1
    assert main(["line-backup-check", "--root", str(tmp_path / "none")]) == 1


def test_scratch_folder_is_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "Backup"
    _make_encrypted_backup(root, name="enc", date=datetime(2026, 12, 9))
    scratch_parent = tmp_path / "scratch"
    scratch_parent.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch_parent))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", None)
    check(find_backups(root)[0], PASSWORD)
    assert list(scratch_parent.iterdir()) == []


def test_crypto_pieces() -> None:
    attributes, entries = parse_keybag(_record("UUID", b"k" * 16) + _record("UUID", b"c" * 16))
    assert attributes == {"UUID": b"k" * 16} and entries == [{"UUID": b"c" * 16}]
    key = os.urandom(32)
    data = b"hello world, more than one block of text"
    assert decrypt(key, _encrypt(key, data)) == data
    # valid padding wins over the recorded size; the size only cuts unpadded data
    assert decrypt(key, _encrypt(key, data), size=5) == data
    unpadded = (
        Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).encryptor().update(b"A" * 31 + b"\x00")
    )
    assert decrypt(key, unpadded, size=31) == b"A" * 31
    with pytest.raises(BackupCryptoError, match="unsafe"):
        password_key({"SALT": b"s", "ITER": 10_000_000}, b"pw")
    assert file_info(None).wrapped_key is None
    assert file_info(b"not a plist").size is None
    with pytest.raises(WrongPassword):
        salt = {"SALT": b"s" * 20, "ITER": 1}
        wrapped = aes_key_wrap(password_key(salt, b"right"), os.urandom(32))
        bag = _record("UUID", b"k" * 16) + _record("SALT", salt["SALT"]) + _record("ITER", 1)
        bag += _record("UUID", b"c" * 16) + _record("CLAS", 3) + _record("WRAP", 2)
        bag += _record("WPKY", wrapped)
        BackupKeys.unlock(bag, "wrong")


def test_describe_chats() -> None:
    messages = Messages()
    messages.people = {"u1": "Bobby", "u2": "Ann"}
    messages.titles = {"c1": CHAT_NAME}
    messages.group_sizes = {"c1": 40}
    messages.members["r1"] = {"u1", "u2"}
    assert messages.describe("c1") == {"type": "group", "name": CHAT_NAME, "members": 40}
    assert messages.describe("r1") == {
        "type": "multi-person chat (not a group)",
        "name": "Ann, Bobby",
        "members": 3,
    }
    assert messages.describe("u9")["name"] == "(no name found)"


def test_name_shapes_and_timestamps() -> None:
    assert name_shape("600000000000000002.thumb") == "N18.thumb"
    assert name_shape("Alex holiday.pdf") == "A4 A7.pdf"
    assert name_shape("deadbeefcafe_2") == "H12_N1"
    assert name_shape("聖誕詩班.secret") == "A4.?"
    assert name_shape("a1b2-photo") == "H4-A5"
    assert name_shape("p1x.jpg") == "X3.jpg"
    assert name_shape(".hidden") == ".A6"
    assert message_id("600000000000000002.thumb") == "600000000000000002"
    assert message_id("thumb_6000") is None
    thumbnail = MediaFile("thumbnails", "c", "n", "jpeg")
    assert media_file("a/Message Thumbnails/c/n", "jpeg") == thumbnail
    assert media_file("a/Message Attachments/n", "jpeg").chat is None
    assert media_file("a/Other/n", "jpeg") is None
    assert timestamp(1700000000000)[1] == "milliseconds since 1970"
    assert timestamp(1700000000)[1] == "seconds since 1970"
    assert timestamp(700000000.5)[0].year == 2023
    assert timestamp(None) == (None, "missing")
    assert timestamp("soon") == (None, "text")


def test_masking() -> None:
    with pytest.raises(BackupError):
        find_backups(Path("/nonexistent/sift-test"))
    assert mask_part("Message Attachments") == "Message Attachments"
    assert mask_part(MID) == "<id>"
    assert mask_part("P_" + MID) == "<id>"
    assert mask_part(CHAT_NAME) == "<name>"
    assert mask_part("Alex Chen's photos!") == "<name>"
    assert mask_part("1700000000") == "<id>"
    assert masked_folder("a/b/c/d/e/f/g/h/file") == "a/b/c/d/e/f/…"
    assert masked_folder("file") == "."
    assert sniff(JPEG) == "jpeg"
    assert sniff(b"\x00\x00\x00\x18ftypheic") == "heic/avif"
    assert sniff(b"\x00\x00\x00\x18ftypqt  ") == "video (mp4/mov)"
    assert sniff(b"") == "empty"
