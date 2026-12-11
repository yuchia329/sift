"""Reading Messages' own database on the owner's Mac (iMessage and SMS).

Messages keeps every conversation in ~/Library/Messages/chat.db, and the photos, videos and
files under ~/Library/Messages/Attachments. macOS protects both: the terminal that runs
`make collect-imessage` needs Full Disk Access (System Settings > Privacy & Security). It
runs on the Mac only, never on the server.

Like WhatsApp's database (whatsapp_db.py), chat.db is copied with SQLite's backup API into
a private temporary folder, read there and the copy deleted; nothing is written to
Messages' folder. Its schema is Apple's and undocumented, so every column is looked up
before use and `check` reports what is missing.

What becomes a chat: one per conversation as Messages shows it. A person's iMessage and SMS
threads (same phone number or address) are one chat. Reactions (tapbacks) and group events
(renames, people added) are left out. Names come from the Mac's Contacts database when it
is readable; otherwise a phone number or address is shown, as Messages does.

Nothing here logs names, numbers or message text.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .model import ChatMessage
from .whatsapp_db import CORE_DATA_EPOCH, WaChat, WaFile

MESSAGES_DIR = Path.home() / "Library" / "Messages"
DATABASE = "chat.db"
ADDRESS_BOOK = Path.home() / "Library" / "Application Support" / "AddressBook"

STYLE_GROUP = 43  # chat.style; 45 is one-to-one
# The text of a message whose only content is an attachment.
OBJECT_REPLACEMENT = "￼"
_NANOSECONDS = 10**9

# What is read when present. The first columns of each table are required.
_COLUMNS = {
    "chat": ["ROWID", "chat_identifier", "display_name", "style", "guid"],
    "message": [
        "ROWID",
        "date",
        "is_from_me",
        "guid",
        "text",
        "attributedBody",
        "handle_id",
        "associated_message_type",
        "item_type",
        "cache_has_attachments",
    ],
    "handle": ["ROWID", "id"],
    "chat_message_join": ["chat_id", "message_id"],
    "chat_handle_join": ["chat_id", "handle_id"],
    "attachment": ["ROWID", "guid", "filename", "mime_type", "transfer_name", "is_sticker"],
    "message_attachment_join": ["message_id", "attachment_id"],
}
_REQUIRED = {
    "chat": 2,
    "message": 4,
    "handle": 2,
    "chat_message_join": 2,
    "chat_handle_join": 0,
    "attachment": 0,
    "message_attachment_join": 0,
}

_MIME_LABELS = (("image/", "photo"), ("video/", "video"), ("audio/", "audio"))


class MessagesError(Exception):
    """The database is missing, blocked by macOS, or not one this version can read."""


@dataclass(slots=True)
class _Conversation:
    identifier: str
    title: str
    is_group: bool
    rows: list[int] = field(default_factory=list)  # chat ROWIDs (iMessage, SMS)


def chat_key(identifier: str) -> str:
    return hashlib.sha256(f"imessage:{identifier}".encode()).hexdigest()[:20]


def chat_id_for_key(key: str) -> str:
    return f"imessage-{key[:10]}"


@contextmanager
def snapshot(database: Path) -> Iterator[sqlite3.Connection]:
    """A private, consistent copy of chat.db (Messages may be running), deleted after."""
    blocked = (
        "macOS blocked access to Messages. Give your terminal app Full Disk Access (System"
        " Settings > Privacy & Security > Full Disk Access), then open a new terminal window."
    )
    try:
        exists = database.is_file()
    except PermissionError:
        raise MessagesError(blocked) from None
    if not exists:
        raise MessagesError(
            f"no Messages database at {database}. Sign in to Messages on this Mac, or give"
            " your terminal Full Disk Access if Messages is set up."
        )
    with TemporaryDirectory(prefix="sift-im-") as folder:  # mode 0700
        copy = Path(folder) / "chat.sqlite"
        try:
            source = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            try:
                target = sqlite3.connect(copy)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
        except sqlite3.Error as exc:
            if "authoriz" in str(exc) or "unable to open" in str(exc):
                raise MessagesError(blocked) from None
            raise MessagesError(
                f"could not read the Messages database ({type(exc).__name__}). {blocked}"
            ) from None
        conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for table, wanted in _COLUMNS.items():
        try:
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            present = set()
        found[table] = [c for c in wanted if c in present]
    return found


def _readable(cols: dict[str, list[str]]) -> bool:
    return all(
        len(cols[table]) >= need and cols[table][:need] == _COLUMNS[table][:need]
        for table, need in _REQUIRED.items()
    )


def check(conn: sqlite3.Connection, messages_dir: Path) -> dict[str, Any]:
    """What can be read, as counts only: for reporting a schema this version does not know."""
    cols = columns(conn)
    report: dict[str, Any] = {
        "missing_columns": {
            table: [c for c in wanted if c not in cols[table]]
            for table, wanted in _COLUMNS.items()
            if len(cols[table]) < len(wanted)
        },
        "readable": _readable(cols),
    }
    for table in ("chat", "message", "handle", "attachment"):
        if cols[table]:
            report[f"{table}_rows"] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    if {"text", "attributedBody"} <= set(cols["message"]):
        report["messages_text_only_in_attributed_body"] = conn.execute(
            "SELECT COUNT(*) FROM message WHERE (text IS NULL OR text = '')"
            " AND attributedBody IS NOT NULL"
        ).fetchone()[0]
    if "filename" in cols["attachment"]:
        on_disk = missing = 0
        for (name,) in conn.execute("SELECT filename FROM attachment WHERE filename IS NOT NULL"):
            if attachment_path(messages_dir, name) is not None:
                on_disk += 1
            else:
                missing += 1
        report["attachments_on_disk"] = on_disk
        report["attachments_not_on_disk"] = missing
    return report


def attachment_path(messages_dir: Path, filename: str | None) -> Path | None:
    """An attachment's path on the Mac, if it exists inside Messages' folder."""
    if not filename:
        return None
    raw = filename
    if raw.startswith("~/"):
        raw = str(Path.home() / raw[2:])
    root = messages_dir.resolve()
    path = Path(raw)
    if not path.is_absolute():
        path = messages_dir / path
    try:
        path = path.resolve()
        if root in path.parents and path.is_file():
            return path
    except OSError:
        return None
    return None


def decode_attributed_body(blob: bytes | None) -> str:
    """The plain text inside an NSAttributedString archive (typedstream), which newer macOS
    versions store instead of `text`. Only the string is read; formatting is ignored."""
    if not blob:
        return ""
    start = blob.find(b"NSString")
    if start < 0:
        return ""
    marker = blob.find(b"\x01\x2b", start)  # '+': a C string follows
    if marker < 0:
        return ""
    i = marker + 2
    if i >= len(blob):
        return ""
    length = blob[i]
    i += 1
    if length == 0x81:  # a 16-bit length
        length = int.from_bytes(blob[i : i + 2], "little")
        i += 2
    elif length == 0x82:  # a 32-bit length
        length = int.from_bytes(blob[i : i + 4], "little")
        i += 4
    return blob[i : i + length].decode("utf-8", errors="replace")


def message_date(value: Any) -> datetime | None:
    """Messages' dates: nanoseconds since 2001 (seconds in old databases)."""
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    seconds = value / _NANOSECONDS if value > 10**11 else value
    try:
        return datetime.fromtimestamp(seconds + CORE_DATA_EPOCH, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def read_chats(
    conn: sqlite3.Connection,
    messages_dir: Path,
    *,
    me: str,
    contacts: dict[str, str] | None = None,
) -> list[WaChat]:
    cols = columns(conn)
    if not _readable(cols):
        raise MessagesError(
            "this Messages database has an unknown layout; run `make collect-imessage CHECK=1`"
            " and report the missing columns it lists (no names or messages are shown)"
        )
    contacts = contacts or {}
    handles = {
        row["ROWID"]: row["id"] or "" for row in conn.execute("SELECT ROWID, id FROM handle")
    }
    names = {rowid: person(handle, contacts) for rowid, handle in handles.items()}
    members = _members(conn, cols, names)
    attachments = _attachments(conn, cols)
    chats: list[WaChat] = []
    for conversation in _conversations(conn, cols, members, contacts):
        key = chat_key(conversation.identifier)
        chat = WaChat(
            key=key,
            chat_id=chat_id_for_key(key),
            title=conversation.title,
            is_group=conversation.is_group,
            app="imessage",
        )
        _fill(
            chat,
            conn,
            cols,
            conversation.rows,
            me=me,
            names=names,
            attachments=attachments,
            messages_dir=messages_dir,
        )
        if chat.messages:
            chats.append(chat)
    return chats


def _conversations(
    conn: sqlite3.Connection,
    cols: dict[str, list[str]],
    members: dict[int, list[str]],
    contacts: dict[str, str],
) -> list[_Conversation]:
    wanted = ", ".join(cols["chat"])
    by_identifier: dict[str, _Conversation] = {}
    for row in conn.execute(f"SELECT {wanted} FROM chat ORDER BY ROWID"):
        row = dict(row)
        identifier = (row.get("chat_identifier") or "").strip()
        if not identifier:
            continue
        is_group = row.get("style") == STYLE_GROUP
        conversation = by_identifier.get(identifier)
        if conversation is None:
            if is_group:
                people = members.get(row["ROWID"], [])
                title = (row.get("display_name") or "").strip() or _group_title(people)
            else:
                title = person(identifier, contacts)
            conversation = by_identifier[identifier] = _Conversation(identifier, title, is_group)
        elif is_group and not conversation.title and (row.get("display_name") or "").strip():
            conversation.title = row["display_name"].strip()
        conversation.rows.append(row["ROWID"])
    return list(by_identifier.values())


def _group_title(people: list[str]) -> str:
    if not people:
        return "Group"
    shown = ", ".join(people[:3])
    return shown + (f" +{len(people) - 3}" if len(people) > 3 else "")


def _members(
    conn: sqlite3.Connection, cols: dict[str, list[str]], names: dict[int, str]
) -> dict[int, list[str]]:
    if len(cols["chat_handle_join"]) < 2:
        return {}
    members: dict[int, list[str]] = {}
    for chat_rowid, handle_rowid in conn.execute(
        "SELECT chat_id, handle_id FROM chat_handle_join ORDER BY rowid"
    ):
        name = names.get(handle_rowid)
        if name:
            members.setdefault(chat_rowid, []).append(name)
    return members


def _attachments(
    conn: sqlite3.Connection, cols: dict[str, list[str]]
) -> dict[int, list[dict[str, Any]]]:
    if len(cols["attachment"]) < 3 or len(cols["message_attachment_join"]) < 2:
        return {}
    wanted = ", ".join(f"a.{c}" for c in cols["attachment"])
    out: dict[int, list[dict[str, Any]]] = {}
    for row in conn.execute(
        f"SELECT j.message_id AS message_id, {wanted} FROM message_attachment_join j"
        " JOIN attachment a ON a.ROWID = j.attachment_id ORDER BY j.message_id, a.ROWID"
    ):
        row = dict(row)
        out.setdefault(row.pop("message_id"), []).append(row)
    return out


def _fill(
    chat: WaChat,
    conn: sqlite3.Connection,
    cols: dict[str, list[str]],
    chat_rows: list[int],
    *,
    me: str,
    names: dict[int, str],
    attachments: dict[int, list[dict[str, Any]]],
    messages_dir: Path,
) -> None:
    digest = hashlib.sha256(chat.title.encode())
    wanted = ", ".join(f"m.{c}" for c in cols["message"])
    marks = ",".join("?" * len(chat_rows))
    rows = conn.execute(
        f"SELECT DISTINCT {wanted} FROM chat_message_join j JOIN message m"
        f" ON m.ROWID = j.message_id WHERE j.chat_id IN ({marks}) ORDER BY m.date, m.ROWID",
        chat_rows,
    )
    for raw in rows:
        row = dict(raw)
        if row.get("associated_message_type") or row.get("item_type"):
            continue  # a reaction, or a group event (rename, people added or removed)
        date = message_date(row.get("date"))
        if date is None:
            continue
        text = row.get("text") or decode_attributed_body(row.get("attributedBody"))
        text = text.replace(OBJECT_REPLACEMENT, "").strip()
        if row.get("is_from_me"):
            sender = me
        elif chat.is_group:
            sender = names.get(row.get("handle_id") or -1) or "(unknown)"
        else:
            sender = chat.title
        ref = str(row.get("guid") or f"m{row['ROWID']}")
        files = attachments.get(row["ROWID"], [])
        digest.update(f"{ref}|{len(text)}|{len(files)}\n".encode())
        if not files:
            if text:
                chat.messages.append(ChatMessage(date, sender, text, "text"))
            continue
        caption_used = False
        for index, item in enumerate(files):
            file_ref = str(item.get("guid") or f"{ref}-{index}")
            mime = (item.get("mime_type") or "").strip()
            name = (item.get("transfer_name") or "").strip()
            if not name and item.get("filename"):
                name = Path(item["filename"]).name
            if item.get("is_sticker"):
                chat.messages.append(ChatMessage(date, sender, "[sticker]", "media"))
                continue
            if name.endswith(".pluginPayloadAttachment"):
                continue  # a link preview: the link itself is in the text
            label = next((lab for prefix, lab in _MIME_LABELS if mime.startswith(prefix)), "")
            label = label or "document"
            caption = "" if caption_used else text
            caption_used = True
            body = f"[{label}{': ' + name if label == 'document' and name else ''}]"
            chat.messages.append(ChatMessage(date, sender, f"{body} {caption}".strip(), "media"))
            chat.file_refs.add(file_ref)
            path = attachment_path(messages_dir, item.get("filename"))
            if path is not None:
                chat.files.append(
                    WaFile(
                        ref=file_ref,
                        date=date,
                        sender=sender,
                        name=name or path.name,
                        caption=caption,
                        mime=mime,
                        path=path,
                        thumbnail=None,
                    )
                )
        if text and not caption_used:  # only a link preview or stickers came with it
            chat.messages.append(ChatMessage(date, sender, text, "text"))
    digest.update(f"{chat.is_group}|{len(chat.files)}".encode())
    chat.fingerprint = digest.hexdigest()[:24]


# ----- names from Contacts -----

_DIGITS = re.compile(r"\D+")


def phone_key(value: str) -> str:
    """The last ten digits of a phone number: "+1 (555) 010-2030" and "5550102030" match."""
    digits = _DIGITS.sub("", value)
    return digits[-10:] if len(digits) >= 7 else ""


def person(handle: str, contacts: dict[str, str]) -> str:
    """A contact's name for a phone number or address, else the number or address."""
    handle = handle.strip()
    if not handle:
        return ""
    if "@" in handle:
        return contacts.get(handle.lower(), handle)
    return contacts.get(phone_key(handle), handle)


def read_contacts(address_book: Path = ADDRESS_BOOK) -> dict[str, str]:
    """{phone key or lowercase address: name} from the Mac's Contacts databases, if
    readable (Full Disk Access covers them too). Empty when they are not."""
    try:
        paths = sorted(address_book.glob("Sources/*/AddressBook-v22.abcddb"))
        main = address_book / "AddressBook-v22.abcddb"
        if main.is_file():
            paths.append(main)
    except OSError:
        return {}
    contacts: dict[str, str] = {}
    for path in paths:
        try:
            with snapshot(path) as conn:
                contacts.update(_contacts_from(conn))
        except (MessagesError, sqlite3.Error, OSError):
            continue
    return contacts


def _contacts_from(conn: sqlite3.Connection) -> dict[str, str]:
    def present(table: str) -> set[str]:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

    record = present("ZABCDRECORD")
    if not {"Z_PK", "ZFIRSTNAME", "ZLASTNAME"} <= record:
        return {}
    extra = [c for c in ("ZORGANIZATION", "ZNICKNAME") if c in record]
    names: dict[int, str] = {}
    for row in conn.execute(
        f"SELECT Z_PK, ZFIRSTNAME, ZLASTNAME{''.join(', ' + c for c in extra)} FROM ZABCDRECORD"
    ):
        row = dict(row)
        full = " ".join(
            part.strip() for part in (row["ZFIRSTNAME"], row["ZLASTNAME"]) if part and part.strip()
        )
        full = full or (row.get("ZNICKNAME") or "").strip() or (row.get("ZORGANIZATION") or "")
        if full.strip():
            names[row["Z_PK"]] = full.strip()
    out: dict[str, str] = {}
    if {"ZOWNER", "ZFULLNUMBER"} <= present("ZABCDPHONENUMBER"):
        for owner, number in conn.execute("SELECT ZOWNER, ZFULLNUMBER FROM ZABCDPHONENUMBER"):
            key = phone_key(number or "")
            if key and owner in names:
                out.setdefault(key, names[owner])
    if {"ZOWNER", "ZADDRESS"} <= present("ZABCDEMAILADDRESS"):
        for owner, address in conn.execute("SELECT ZOWNER, ZADDRESS FROM ZABCDEMAILADDRESS"):
            if address and owner in names:
                out.setdefault(address.strip().lower(), names[owner])
    return out
