"""Reading LINE's chats and their photos and files from a Finder backup of the owner's iPhone.

LINE for Mac encrypts its history, but the iPhone app's data is part of a local Finder backup
(see line_backup.py for the layout and line_links.py for how files tie to messages):

- Messages sit in Core Data databases: `ZMESSAGE` (server id `ZID`, `ZCHAT`, `ZCONTENTTYPE`,
  `ZTIMESTAMP` in milliseconds since 1970, `ZTEXT`, `ZSENDER`, empty for the owner's own
  messages), `ZCHAT` (`ZMID`, the chat's LINE id) and `ZUSER` (names).
- Full-size files are `Message Attachments/<chat id>/<ZID>[.jpg|.mp4|_<name>]`, previews are
  `Message Thumbnails/<chat id>/<ZID>.thumb`. A photo LINE never downloaded to the phone has
  only the preview, or nothing.

`open_backup` decrypts what it needs into a private temporary folder (deleted at the end) and
gives chats in the same shape as WhatsApp's (`WaChat`), so `collect.py` sends them with the
same protocol. Files are read and decrypted only when sent. Runs on the Mac only (`make
collect-line`), never on the server, and never writes to the backup. Nothing here logs or
prints names, ids or message text; only `--list` shows chat names, on the owner's terminal.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .ios_backup import BackupCryptoError
from .line_backup import LINE_DOMAIN, Backup, BackupError, _Reader, sniff
from .line_links import MEDIA_FOLDERS, Messages, _wordlike, message_id, timestamp
from .model import ChatMessage
from .whatsapp_db import WaChat

SKIP_PATH = Path.home() / "Library" / "Application Support" / "SIFT" / "line-skip.json"

# LINE's content types, as the owner's backup showed them (line_links.py)
PHOTO_TYPES = {1, 96, 112}
FILE_LABELS = {1: "photo", 96: "photo", 112: "photo", 2: "video", 3: "voice message", 14: "file"}
PLACEHOLDERS = {7: "sticker"}
SKIPPED_TYPES = {6}  # calls
# Chats the owner is in: one-to-one (u), groups (c) and multi-person chats (r). Others are
# open chats (communities of strangers), left out unless asked for.
PRIVATE_CHAT = re.compile(r"[ucr][0-9a-f]{32}")


@dataclass(slots=True)
class LineFile:
    """A file inside the backup, read (and decrypted) only when it is sent."""

    ref: str  # the message's server id, unique in the chat
    date: datetime
    sender: str
    name: str
    caption: str
    mime: str
    size: int
    small_only: bool  # LINE kept only its preview: that is what is sent
    _source: _Source = field(repr=False)
    _file: tuple[str, bytes | None] = field(repr=False)
    _thumbnail: tuple[str, bytes | None] | None = field(repr=False, default=None)

    def read(self) -> bytes:
        return self._source.read(*self._file)

    def read_thumbnail(self) -> bytes:
        if self._thumbnail is None:
            return b""
        try:
            return self._source.read(*self._thumbnail)
        except (OSError, BackupCryptoError):
            return b""


@dataclass(frozen=True, slots=True)
class ChatSummary:
    """One chat for `--list`, on the owner's own terminal."""

    chat_id: str
    kind: str
    name: str
    messages: int
    photos: int
    newest: datetime | None
    skipped: bool


def chat_key(mid: str) -> str:
    return hashlib.sha256(f"line:{mid}".encode()).hexdigest()[:20]


def chat_id_for_key(key: str) -> str:
    return f"line-{key[:10]}"


class _Source:
    def __init__(self, reader: _Reader) -> None:
        self.reader = reader

    def read(self, file_id: str, blob: bytes | None) -> bytes:
        return self.reader.read(file_id, blob)


@dataclass(slots=True)
class _Media:
    attachments: dict[tuple[str, str], tuple[str, str, bytes | None]] = field(default_factory=dict)
    thumbnails: dict[tuple[str, str], tuple[str, str, bytes | None]] = field(default_factory=dict)


class LineBackup:
    """An opened backup: its message databases (decrypted copies) and its media files."""

    def __init__(self, reader: _Reader, databases: list[Path], media: _Media) -> None:
        self._reader = reader
        self._source = _Source(reader)
        self.databases = databases
        self.media = media

    def read_chats(
        self,
        *,
        me: str,
        skip: set[str] | frozenset[str] = frozenset(),
        open_chats: bool = False,
        files_since: datetime | None = None,
    ) -> tuple[list[WaChat], dict[str, int]]:
        """Every chat with messages, in WhatsApp's shape, except the skipped ones (SIFT chat
        ids). `files_since` leaves out files of older messages (their messages stay). The
        counts say what was left out."""
        names = Messages()
        rows: dict[str, list[tuple[Any, ...]]] = {}
        for path in self.databases:
            with _connect(path) as conn:
                names.add_names(conn)
                for row in _message_rows(conn):
                    rows.setdefault(row[1], []).append(row)
        left_out = {"skipped_chats": 0, "open_chats": 0}
        chats: list[WaChat] = []
        for mid, chat_rows in rows.items():
            key = chat_key(mid)
            chat_id = chat_id_for_key(key)
            if chat_id in skip:
                left_out["skipped_chats"] += 1
                continue
            if not PRIVATE_CHAT.fullmatch(mid) and not open_chats:
                left_out["open_chats"] += 1
                continue
            described = names.describe(mid)
            title = described["name"] if described["name"] != "(no name found)" else ""
            chat = WaChat(
                key=key,
                chat_id=chat_id,
                title=title or "LINE chat",
                is_group=not mid.startswith("u"),
                app="line",
            )
            self._fill(chat, mid, chat_rows, names, me=me, files_since=files_since)
            if chat.messages:
                chats.append(chat)
        return chats, left_out

    def summaries(self, skip: set[str] | frozenset[str]) -> list[ChatSummary]:
        """Every chat with its name and counts, most messages first: for `--list` only."""
        names = Messages()
        counts: dict[str, list[int]] = {}
        newest: dict[str, float] = {}
        for path in self.databases:
            with _connect(path) as conn:
                names.add_names(conn)
                for _, mid, content, stamp, _, _ in _message_rows(conn):
                    count = counts.setdefault(mid, [0, 0])
                    count[0] += 1
                    count[1] += int(content in PHOTO_TYPES)
                    if isinstance(stamp, int | float):
                        newest[mid] = max(newest.get(mid, 0), float(stamp))
        out = []
        for mid, (messages, photos) in counts.items():
            chat_id = chat_id_for_key(chat_key(mid))
            described = names.describe(mid)
            out.append(
                ChatSummary(
                    chat_id=chat_id,
                    kind=described["type"],
                    name=described["name"],
                    messages=messages,
                    photos=photos,
                    newest=timestamp(newest[mid])[0] if mid in newest else None,
                    skipped=chat_id in skip,
                )
            )
        return sorted(out, key=lambda s: s.messages, reverse=True)

    def _fill(
        self,
        chat: WaChat,
        mid: str,
        rows: list[tuple[Any, ...]],
        names: Messages,
        *,
        me: str,
        files_since: datetime | None,
    ) -> None:
        digest = hashlib.sha256(chat.title.encode())
        rows.sort(key=lambda r: r[3] if isinstance(r[3], int | float) else 0)
        for zid, _, content, stamp, text, sender_mid in rows:
            date, _ = timestamp(stamp)
            if date is None or content in SKIPPED_TYPES:
                continue
            if sender_mid is _OWNER:
                sender = me
            elif isinstance(sender_mid, str):
                sender = names.people.get(sender_mid) or (
                    chat.title if not chat.is_group else "(unknown)"
                )
            else:
                sender = chat.title if not chat.is_group else "(unknown)"
            # A text message's text is the owner's or a friend's words; other messages may
            # carry encoded metadata in ZTEXT, kept only when it reads like words.
            words = text.strip() if isinstance(text, str) else ""
            if content != 0 and not _wordlike(words):
                words = ""
            ref = str(zid) if zid not in (None, "") else ""
            digest.update(f"{ref}|{content}|{len(words)}\n".encode())
            if content in FILE_LABELS:
                found = self._file(chat, mid, ref, content, date, sender, words, files_since)
                label = FILE_LABELS[content]
                name = found.name if found is not None and content == 14 else ""
                body = f"[{label}{': ' + name if name else ''}]"
                chat.messages.append(ChatMessage(date, sender, f"{body} {words}".strip(), "media"))
            elif content in PLACEHOLDERS:
                placeholder = f"[{PLACEHOLDERS[content]}]"
                chat.messages.append(ChatMessage(date, sender, placeholder, "media"))
            elif words:
                chat.messages.append(ChatMessage(date, sender, words, "text"))
        digest.update(f"{chat.is_group}|{len(chat.file_refs)}".encode())
        chat.fingerprint = digest.hexdigest()[:24]

    def _file(
        self,
        chat: WaChat,
        mid: str,
        ref: str,
        content: int,
        date: datetime,
        sender: str,
        caption: str,
        files_since: datetime | None,
    ) -> LineFile | None:
        if not ref:
            return None
        full = self.media.attachments.get((mid, ref))
        thumb = self.media.thumbnails.get((mid, ref))
        if full is None and thumb is None:
            return None
        # A small copy gets its own ref, so the full-size file replaces it once a later
        # backup has it (the server forgets refs a chat no longer lists).
        file_ref = ref if full is not None else f"{ref}-small"
        chat.file_refs.add(file_ref)
        label = FILE_LABELS[content]
        if full is not None:
            file_id, name, blob = full
            mime = _mime(name, content)
            shown = _shown_name(name, ref, label, mime)
            small_only = False
        else:
            assert thumb is not None
            file_id, _, blob = thumb
            mime = "image/jpeg"
            shown = f"{label} (small copy).jpg" if label == "photo" else f"{label} (preview).jpg"
            small_only = True
        try:
            size = self._reader.size(file_id, blob)
        except OSError:
            return None
        found = LineFile(
            ref=file_ref,
            date=date,
            sender=sender,
            name=shown,
            caption=caption,
            mime=mime,
            size=size,
            small_only=small_only,
            _source=self._source,
            _file=(file_id, blob),
            _thumbnail=(thumb[0], thumb[2]) if thumb is not None and full is not None else None,
        )
        if files_since is None or date >= files_since:
            chat.files.append(found)  # type: ignore[arg-type]
        return found


_OWNER = object()  # the sender of a message LINE stores without one: the owner


def _message_rows(conn: sqlite3.Connection) -> Iterator[tuple[Any, ...]]:
    """(zid, chat id, content type, timestamp, text, sender id or _OWNER) for every message."""
    if not _has(conn, "ZMESSAGE", {"ZID", "ZCHAT", "ZCONTENTTYPE", "ZTIMESTAMP", "ZTEXT"}):
        return
    if not _has(conn, "ZCHAT", {"Z_PK", "ZMID"}):
        return
    senders = _has(conn, "ZMESSAGE", {"ZSENDER"}) and _has(conn, "ZUSER", {"Z_PK", "ZMID"})
    sql = (
        "SELECT m.ZID, c.ZMID, m.ZCONTENTTYPE, m.ZTIMESTAMP, m.ZTEXT, "
        + ("m.ZSENDER, u.ZMID" if senders else "NULL, NULL")
        + " FROM ZMESSAGE m JOIN ZCHAT c ON c.Z_PK = m.ZCHAT"
        + (" LEFT JOIN ZUSER u ON u.Z_PK = m.ZSENDER" if senders else "")
    )
    for zid, mid, content, stamp, text, sender_key, sender in conn.execute(sql):
        if not isinstance(mid, str) or not mid:
            continue
        who: object = sender if isinstance(sender, str) else None
        if senders and sender_key is None:
            who = _OWNER
        yield (zid, mid, content if isinstance(content, int) else None, stamp, text, who)


def _has(conn: sqlite3.Connection, table: str, columns: set[str]) -> bool:
    return columns <= {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


@contextmanager
def _connect(path: Path, *, immutable: bool = False) -> Iterator[sqlite3.Connection]:
    """A database opened read-only. The private copies of LINE's databases are opened
    normally, so SQLite reads their write-ahead log (the newest messages) too."""
    if immutable:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    else:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA query_only = 1")
    try:
        yield conn
    finally:
        conn.close()


def _mime(name: str, content: int) -> str:
    suffix = Path(name).suffix.lower()
    if suffix == ".mp4":
        return "audio/mp4" if content == 3 else "video/mp4"
    if suffix in (".jpg", ".jpeg", ".thumb"):
        return "image/jpeg"
    guessed = mimetypes.guess_type(f"x{suffix}")[0] if suffix else None
    if guessed:
        return guessed
    return {1: "image/jpeg", 96: "image/jpeg", 112: "image/jpeg", 2: "video/mp4"}.get(
        content, "audio/mp4" if content == 3 else ""
    )


def _shown_name(name: str, ref: str, label: str, mime: str) -> str:
    """A file's name as SIFT shows it: a document keeps its own ("<id>_score.pdf"), a photo,
    video or voice message gets a plain one (LINE names those by message id only)."""
    rest = name[len(ref) :] if name.startswith(ref) else name
    if rest.startswith("_") and len(rest) > 1:
        return rest[1:]
    suffix = mimetypes.guess_extension(mime) if mime else None
    if mime == "audio/mp4":
        suffix = ".m4a"
    elif mime == "image/jpeg":
        suffix = ".jpg"
    return f"{label}{suffix or ''}"


@contextmanager
def open_backup(backup: Backup, password: str | None) -> Iterator[LineBackup]:
    """The backup's LINE data, readable until the block ends; the scratch folder is deleted
    then. Raises BackupError for a wrong password, a missing Manifest.db or no LINE data."""
    if backup.encrypted and not password:
        raise BackupError("this backup is encrypted: the backup password is needed")
    if not (backup.path / "Manifest.db").is_file():
        raise BackupError("this backup has no Manifest.db (unfinished or an old format)")
    with TemporaryDirectory(prefix="sift-line-") as scratch:
        reader = _Reader.open(backup, password, Path(scratch))
        media = _Media()
        databases: list[Path] = []
        with _connect(reader.manifest, immutable=True) as conn:
            rows = conn.execute(
                "SELECT fileID, domain, relativePath, file FROM Files WHERE flags = 1"
            ).fetchall()
        by_path = {(r[1], r[2]): r for r in rows}
        for file_id, domain, relative_path, blob in rows:
            if not domain or not LINE_DOMAIN.search(domain) or not relative_path:
                continue
            parts = relative_path.split("/")
            role = next(
                (MEDIA_FOLDERS[p] for p in parts[:-2] if p in MEDIA_FOLDERS),
                None,
            )
            if role is not None:
                index = max(i for i, p in enumerate(parts[:-1]) if p in MEDIA_FOLDERS)
                if index + 3 != len(parts):  # <folder>/<chat id>/<file>
                    continue
                chat, name = parts[index + 1], parts[-1]
                zid = message_id(name)
                if zid:
                    target = media.attachments if role == "attachments" else media.thumbnails
                    target[(chat, zid)] = (file_id, name, blob)
                continue
            if "/Messages/" not in f"/{relative_path}" and not relative_path.endswith(
                (".sqlite", ".db")
            ):
                continue
            wal = by_path.get((domain, f"{relative_path}-wal"))
            copy = _decrypted_database(
                reader, (file_id, blob), wal and (wal[0], wal[3]), Path(scratch), len(databases)
            )
            if copy is not None:
                databases.append(copy)
        if not databases:
            raise BackupError(
                "no LINE messages in this backup (is LINE installed on the iPhone, and was the"
                " backup made after it?)"
            )
        yield LineBackup(reader, databases, media)


def _decrypted_database(
    reader: _Reader,
    main: tuple[str, bytes | None],
    wal: tuple[str, bytes | None] | None,
    scratch: Path,
    number: int,
) -> Path | None:
    """A private copy of a database that holds LINE messages, with its write-ahead log (where
    the newest messages may still be), or None."""
    try:
        _, head = reader.head(*main)
        if sniff(head) != "sqlite":
            return None
        data = reader.read(*main)
        log = reader.read(*wal) if wal is not None else b""
    except (OSError, BackupCryptoError):
        return None
    copy = scratch / f"messages-{number}.sqlite"
    _write_private(copy, data)
    if log:
        _write_private(copy.with_name(copy.name + "-wal"), log)
    try:
        with _connect(copy) as conn:
            if _has(conn, "ZMESSAGE", {"ZID", "ZCHAT", "ZTIMESTAMP"}):
                return copy
    except sqlite3.DatabaseError:
        pass
    for leftover in (copy, *copy.parent.glob(copy.name + "-*")):
        leftover.unlink(missing_ok=True)
    return None


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


# ----- the skip list: chats that never go to SIFT -----


def load_skip(path: Path = SKIP_PATH) -> set[str] | None:
    """The skipped chats' SIFT ids, or None before the owner has made the list."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    chats = data.get("chats") if isinstance(data, dict) else None
    if not isinstance(chats, list):
        return None
    return {c for c in chats if isinstance(c, str)}


def save_skip(chats: set[str], path: Path = SKIP_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"version": 1, "chats": sorted(chats)}, f, indent=1)
    tmp.replace(path)
