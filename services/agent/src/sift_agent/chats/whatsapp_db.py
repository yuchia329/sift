"""Reading WhatsApp's own database on the owner's Mac (the WhatsApp desktop app).

The Mac app keeps every chat it has synced in ChatStorage.sqlite, in its group container, and
the photos, videos, voice notes and documents it has downloaded under Message/Media. Unlike an
export, this has every chat at once, message ids, which messages are the owner's, and the
files. It runs on the Mac only (`make collect-whatsapp`), never on the server.

The database is never opened in place for long: it is copied with SQLite's backup API into a
private temporary folder, read there, and the copy deleted. Nothing is written to WhatsApp's
folder. The schema is WhatsApp's private Core Data model, so every column is looked up before
use and a missing one is skipped rather than fatal (`check` reports which are missing).

Nothing here logs names or message text.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .model import App, ChatMessage

CONTAINER = Path.home() / "Library" / "Group Containers" / "group.net.whatsapp.WhatsApp.shared"
DATABASE = "ChatStorage.sqlite"
CONTACTS = "ContactsV2.sqlite"
CORE_DATA_EPOCH = 978_307_200  # 2001-01-01 in Unix seconds

# ZWAMESSAGE.ZMESSAGETYPE values. Unknown types with text are kept as text.
TEXT_TYPES = {0, 7}  # text, text with a link preview
FILE_TYPES = {1: "photo", 2: "video", 3: "audio", 8: "document", 11: "GIF"}
PLACEHOLDERS = {4: "contact card", 5: "location", 15: "sticker", 46: "poll"}
SKIPPED_TYPES = {6, 10, 14}  # group events and calls (system), deleted messages
SESSION_SKIPPED = {3}  # status updates
GROUP_SESSIONS = {1}

_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".heic": "image/heic",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".aac": "audio/aac",
    ".pdf": "application/pdf",
}

# What is read when present. The first columns of each table are required.
_COLUMNS = {
    "ZWACHATSESSION": [
        "Z_PK",
        "ZCONTACTJID",
        "ZPARTNERNAME",
        "ZSESSIONTYPE",
        "ZREMOVED",
    ],
    "ZWAMESSAGE": [
        "Z_PK",
        "ZCHATSESSION",
        "ZMESSAGEDATE",
        "ZISFROMME",
        "ZTEXT",
        "ZMESSAGETYPE",
        "ZSTANZAID",
        "ZGROUPMEMBER",
        "ZMEDIAITEM",
        "ZFROMJID",
    ],
    "ZWAGROUPMEMBER": ["Z_PK", "ZMEMBERJID", "ZCONTACTNAME", "ZFIRSTNAME"],
    "ZWAMEDIAITEM": [
        "Z_PK",
        "ZMEDIALOCALPATH",
        "ZTITLE",
        "ZFILESIZE",
        "ZTHUMBNAILLOCALPATH",
    ],
    "ZWAPROFILEPUSHNAME": ["ZJID", "ZPUSHNAME"],
}
_REQUIRED = {
    "ZWACHATSESSION": 2,
    "ZWAMESSAGE": 3,
    "ZWAGROUPMEMBER": 0,
    "ZWAMEDIAITEM": 0,
    "ZWAPROFILEPUSHNAME": 0,
}


class WhatsAppError(Exception):
    """The database is missing or not one this version can read."""


@dataclass(frozen=True, slots=True)
class WaFile:
    ref: str  # the message's id (stanza id), unique in the chat
    date: datetime
    sender: str
    name: str
    caption: str
    mime: str
    path: Path  # on the Mac; may be missing when WhatsApp has not downloaded it
    thumbnail: Path | None


@dataclass(slots=True)
class WaChat:
    key: str  # a hash of the chat's WhatsApp id: stable across renames, no phone number
    chat_id: str  # SIFT's id for it, e.g. whatsapp-3fa9c01d2e
    title: str
    is_group: bool
    messages: list[ChatMessage] = field(default_factory=list)
    files: list[WaFile] = field(default_factory=list)  # the downloaded ones
    file_refs: set[str] = field(default_factory=set)  # every message that carries a file
    fingerprint: str = ""  # changes when the chat has new or removed messages
    app: App = "whatsapp"  # imessage_db.py reads Messages into the same shape
    history: bool = False  # the owner's activity in an app (meta_export.py, takeout.py)
    me: str | None = None  # the owner's name in this chat, when it differs from --me


def chat_key(jid: str) -> str:
    return hashlib.sha256(f"whatsapp:{jid}".encode()).hexdigest()[:20]


def chat_id_for_key(key: str) -> str:
    return f"whatsapp-{key[:10]}"


@contextmanager
def snapshot(database: Path) -> Iterator[sqlite3.Connection]:
    """A private, consistent copy of the database (WhatsApp may be running), deleted after."""
    if not database.is_file():
        raise WhatsAppError(
            f"no WhatsApp database at {database}. Install WhatsApp for Mac, sign in and let it"
            " sync, and give your terminal access to other apps' data when macOS asks."
        )
    with TemporaryDirectory(prefix="sift-wa-") as folder:  # mode 0700
        copy = Path(folder) / "chats.sqlite"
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
            raise WhatsAppError(
                f"could not read the WhatsApp database ({type(exc).__name__}). If macOS"
                " blocked it, allow your terminal under System Settings > Privacy & Security"
                " > App Management or Full Disk Access."
            ) from None
        conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """The wanted columns that exist, per table."""
    found: dict[str, list[str]] = {}
    for table, wanted in _COLUMNS.items():
        try:
            present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            present = set()
        found[table] = [c for c in wanted if c in present]
    return found


def check(conn: sqlite3.Connection, container: Path) -> dict[str, Any]:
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
    for table in ("ZWACHATSESSION", "ZWAMESSAGE", "ZWAMEDIAITEM"):
        if cols[table]:
            report[f"{table.lower()}_rows"] = conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
    if report["readable"] and "ZMESSAGETYPE" in cols["ZWAMESSAGE"]:
        report["message_types"] = {
            str(row[0]): row[1]
            for row in conn.execute(
                "SELECT ZMESSAGETYPE, COUNT(*) FROM ZWAMESSAGE GROUP BY 1 ORDER BY 2 DESC"
            )
        }
    if "ZMEDIALOCALPATH" in cols["ZWAMEDIAITEM"]:
        on_disk = missing = 0
        for (local,) in conn.execute(
            "SELECT ZMEDIALOCALPATH FROM ZWAMEDIAITEM WHERE ZMEDIALOCALPATH IS NOT NULL"
        ):
            if media_path(container, local) is not None:
                on_disk += 1
            else:
                missing += 1
        report["media_files_on_disk"] = on_disk
        report["media_files_not_downloaded"] = missing
    return report


def _readable(cols: dict[str, list[str]]) -> bool:
    return all(
        len(cols[table]) >= need and cols[table][:need] == _COLUMNS[table][:need]
        for table, need in _REQUIRED.items()
    )


def media_path(container: Path, local: str | None) -> Path | None:
    """A media file's path on the Mac, if it exists inside WhatsApp's folder."""
    if not local:
        return None
    root = container.resolve()
    for base in (container / "Message", container):
        path = (base / local.lstrip("/")).resolve()
        if root in path.parents and path.is_file():
            return path
    return None


def read_chats(
    conn: sqlite3.Connection, container: Path, *, me: str, contacts: dict[str, str] | None = None
) -> list[WaChat]:
    cols = columns(conn)
    if not _readable(cols):
        raise WhatsAppError(
            "this WhatsApp database has an unknown layout; run `make collect-whatsapp CHECK=1`"
            " and report the missing columns it lists (no names or messages are shown)"
        )
    contacts = contacts or {}
    push = _push_names(conn, cols)
    members = _members(conn, cols, contacts, push)
    media = _media(conn, cols)
    chats: list[WaChat] = []
    for session in _select(conn, "ZWACHATSESSION", cols):
        jid = session["ZCONTACTJID"] or ""
        if not jid or jid.endswith("@status") or jid == "status@broadcast":
            continue
        if session.get("ZSESSIONTYPE") in SESSION_SKIPPED or session.get("ZREMOVED"):
            continue
        is_group = session.get("ZSESSIONTYPE") in GROUP_SESSIONS or jid.endswith("@g.us")
        title = (
            (session.get("ZPARTNERNAME") or "").strip()
            or contacts.get(jid, "")
            or push.get(jid, "")
            or _number(jid)
        )
        key = chat_key(jid)
        chat = WaChat(key=key, chat_id=chat_id_for_key(key), title=title, is_group=is_group)
        _fill(
            chat,
            conn,
            cols,
            session["Z_PK"],
            me=me,
            members=members,
            media=media,
            container=container,
            push=push,
            contacts=contacts,
        )
        if chat.messages:
            chats.append(chat)
    return chats


def _fill(
    chat: WaChat,
    conn: sqlite3.Connection,
    cols: dict[str, list[str]],
    session_pk: int,
    *,
    me: str,
    members: dict[int, str],
    media: dict[int, dict[str, Any]],
    container: Path,
    push: dict[str, str],
    contacts: dict[str, str],
) -> None:
    digest = hashlib.sha256(chat.title.encode())
    rows = _select(
        conn, "ZWAMESSAGE", cols, where="ZCHATSESSION = ?", params=(session_pk,), order="Z_PK"
    )
    for row in rows:
        seconds = row["ZMESSAGEDATE"]
        if seconds is None:
            continue
        kind_code = row.get("ZMESSAGETYPE") or 0
        if kind_code in SKIPPED_TYPES:
            continue
        try:
            date = datetime.fromtimestamp(float(seconds) + CORE_DATA_EPOCH, UTC)
        except (OverflowError, OSError, ValueError):
            continue
        text = (row.get("ZTEXT") or "").strip()
        if row.get("ZISFROMME"):
            sender = me
        elif chat.is_group:
            sender = members.get(row.get("ZGROUPMEMBER") or -1) or _person(
                row.get("ZFROMJID") or "", push, contacts
            )
        else:
            sender = chat.title
        ref = str(row.get("ZSTANZAID") or f"pk{row['Z_PK']}")
        digest.update(f"{ref}|{kind_code}|{len(text)}\n".encode())
        if kind_code in FILE_TYPES:
            item = media.get(row.get("ZMEDIAITEM") or -1, {})
            label = FILE_TYPES[kind_code]
            title = (item.get("ZTITLE") or "").strip()
            local = item.get("ZMEDIALOCALPATH") or ""
            name = Path(local).name if local else ""
            caption = text or (title if kind_code != 8 else "")
            if kind_code == 8 and title:
                name = title  # a document's title is its file name
            body = f"[{label}{': ' + name if kind_code == 8 and name else ''}]"
            chat.messages.append(ChatMessage(date, sender, f"{body} {caption}".strip(), "media"))
            chat.file_refs.add(ref)
            path = media_path(container, local)
            if path is not None:
                chat.files.append(
                    WaFile(
                        ref=ref,
                        date=date,
                        sender=sender,
                        name=name or path.name,
                        caption=caption,
                        mime=_MIME.get(path.suffix.lower(), ""),
                        path=path,
                        thumbnail=media_path(container, item.get("ZTHUMBNAILLOCALPATH")),
                    )
                )
        elif kind_code in PLACEHOLDERS:
            chat.messages.append(ChatMessage(date, sender, f"[{PLACEHOLDERS[kind_code]}]", "media"))
        elif text:
            chat.messages.append(ChatMessage(date, sender, text, "text"))
    digest.update(f"{chat.is_group}|{len(chat.files)}".encode())
    chat.fingerprint = digest.hexdigest()[:24]


def read_contacts(container: Path) -> dict[str, str]:
    """Names from WhatsApp's copy of the address book (ContactsV2.sqlite), if readable."""
    path = container / CONTACTS
    if not path.is_file():
        return {}
    try:
        with snapshot(path) as conn:
            present = {r[1] for r in conn.execute("PRAGMA table_info(ZWAADDRESSBOOKCONTACT)")}
            if not {"ZWHATSAPPID", "ZFULLNAME"} <= present:
                return {}
            return {
                f"{row[0]}@s.whatsapp.net" if "@" not in row[0] else row[0]: row[1]
                for row in conn.execute(
                    "SELECT ZWHATSAPPID, ZFULLNAME FROM ZWAADDRESSBOOKCONTACT"
                    " WHERE ZWHATSAPPID IS NOT NULL AND ZFULLNAME IS NOT NULL"
                )
            }
    except (WhatsAppError, sqlite3.Error):
        return {}


def _select(
    conn: sqlite3.Connection,
    table: str,
    cols: dict[str, list[str]],
    *,
    where: str = "",
    params: tuple[Any, ...] = (),
    order: str = "",
) -> list[dict[str, Any]]:
    if not cols[table]:
        return []
    sql = f"SELECT {', '.join(cols[table])} FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if order:
        sql += f" ORDER BY {order}"
    return [dict(row) for row in conn.execute(sql, params)]


def _push_names(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[str, str]:
    if len(cols["ZWAPROFILEPUSHNAME"]) < 2:
        return {}
    return {
        row["ZJID"]: row["ZPUSHNAME"]
        for row in _select(conn, "ZWAPROFILEPUSHNAME", cols)
        if row["ZJID"] and isinstance(row["ZPUSHNAME"], str) and row["ZPUSHNAME"].strip()
    }


def _members(
    conn: sqlite3.Connection,
    cols: dict[str, list[str]],
    contacts: dict[str, str],
    push: dict[str, str],
) -> dict[int, str]:
    if "Z_PK" not in cols["ZWAGROUPMEMBER"]:
        return {}
    names: dict[int, str] = {}
    for row in _select(conn, "ZWAGROUPMEMBER", cols):
        jid = row.get("ZMEMBERJID") or ""
        names[row["Z_PK"]] = (
            (row.get("ZCONTACTNAME") or "").strip()
            or contacts.get(jid, "")
            or (row.get("ZFIRSTNAME") or "").strip()
            or _person(jid, push, {})
        )
    return names


def _media(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[int, dict[str, Any]]:
    if "Z_PK" not in cols["ZWAMEDIAITEM"]:
        return {}
    return {row["Z_PK"]: row for row in _select(conn, "ZWAMEDIAITEM", cols)}


def _person(jid: str, push: dict[str, str], contacts: dict[str, str]) -> str:
    if jid in contacts:
        return contacts[jid]
    if jid in push:
        return f"~{push[jid].strip()}"  # how WhatsApp shows a name that is not a contact
    return _number(jid) or "(unknown)"


def _number(jid: str) -> str:
    user = jid.split("@", 1)[0]
    return f"+{user}" if user.isdigit() else user
