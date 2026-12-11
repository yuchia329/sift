"""SQLite index of media (media.db, next to the mail index).

Two tables:
- media_items: one row per distinct file (by SHA-256): kind, type, size, where the
  original is (object_key), the preview's file name, the text found in it.
- media: one row per place a file appears (an email attachment, a chat message), with the
  file name, caption, sender, date and the email's subject or chat's name. A file sent five
  times is one item and five rows. Search runs over these rows (the item's text is copied in),
  with the same two word indexes as mail: words, and Chinese/Japanese character pairs.

An item whose last row is removed (its email deleted, its chat removed) is an orphan: the
writer deletes its original and preview (`orphans`, `delete_items`).

Photos from the owner's library (`collect-photos`, source "photos", owner "icloud", ref the
photo's Photos id) are items made from a 1600 px JPEG the Mac sends: the item's hash is that
JPEG's, its text is the text read in the photo or the video's speech and on-screen text, and a
video's key frames are its large copies (pages 1..n). `photo_meta` keeps what Photos knows of
each (people, place, labels, albums, its cloud id for the iPhone). The original, when copied to
the bucket (`collect-photos ORIGINALS=1`), is the item's `object_key`, as for other files; an
edited photo's new item takes it over, as Photos keeps the original as it was.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..mail.index import (
    FtsTables,
    TextPlan,
    add_functions,
    cjk_pairs,
    cjk_snippet,
    escape_like,
    fold,
    from_ms,
    migrate,
    share_with_group,
    to_ms,
    where_sql,
)
from ..mail.sanitize import sanitize_line

logger = logging.getLogger(__name__)

_SCHEMA_V1 = """
CREATE TABLE media_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    mime TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    pages INTEGER,
    object_key TEXT,
    preview TEXT,
    text TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE media (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    owner TEXT NOT NULL,
    ref TEXT NOT NULL,
    part TEXT NOT NULL DEFAULT '',
    date INTEGER NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    UNIQUE (source, owner, ref, part)
);
CREATE INDEX media_by_date ON media(date);
CREATE INDEX media_by_item ON media(item_id);
CREATE VIRTUAL TABLE media_fts USING fts5(
    name, caption, title, sender, body, content='media', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER media_fts_insert AFTER INSERT ON media BEGIN
    INSERT INTO media_fts(rowid, name, caption, title, sender, body)
    VALUES (new.id, new.name, new.caption, new.title, new.sender, new.body);
END;
CREATE TRIGGER media_fts_delete AFTER DELETE ON media BEGIN
    INSERT INTO media_fts(media_fts, rowid, name, caption, title, sender, body)
    VALUES ('delete', old.id, old.name, old.caption, old.title, old.sender, old.body);
END;
-- Emails whose attachments have been looked at (kept or not), so each is read once.
CREATE TABLE mail_done (
    account_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    done_at INTEGER NOT NULL,
    PRIMARY KEY (account_id, provider_id)
);
CREATE VIRTUAL TABLE media_cjk USING fts5(text, tokenize='unicode61 remove_diacritics 0');
CREATE TRIGGER media_cjk_delete AFTER DELETE ON media BEGIN
    DELETE FROM media_cjk WHERE rowid = old.id;
END;
"""

# Large copies (photos and PDF pages, at most 1600 px): how many are kept for the item.
# NULL: not made yet (an item stored before large copies existed; the sync job catches up).
_SCHEMA_V2 = """
ALTER TABLE media_items ADD COLUMN large INTEGER;
CREATE INDEX media_items_large_todo ON media_items(id) WHERE large IS NULL;
"""

# Photos from the owner's library: what Photos knows of each (one row per media row).
_SCHEMA_V3 = """
CREATE TABLE photo_meta (
    media_id INTEGER PRIMARY KEY REFERENCES media(id) ON DELETE CASCADE,
    cloud_id TEXT,
    kind TEXT NOT NULL,
    subtypes TEXT NOT NULL DEFAULT '',
    duration REAL,
    favorite INTEGER NOT NULL DEFAULT 0,
    people TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    labels TEXT NOT NULL DEFAULT '',
    albums TEXT NOT NULL DEFAULT '',
    frames TEXT NOT NULL DEFAULT '',
    language TEXT
);
"""

_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3)
PHOTOS_SOURCE = "photos"
PHOTOS_OWNER = "icloud"
PHOTO_KINDS = ("photo", "video", "screenshot", "screen_recording")
# The web service reads an index from this version on (large copies are optional to it), so
# it keeps its media tools while the sync job has not yet upgraded the file.
_READABLE_VERSION = 1
# bm25 weights: file name, caption, subject or chat name, sender, text in the file
MEDIA_TABLES = FtsTables(
    "media", "media_fts", "media_cjk", "bm25(media_fts, 4.0, 4.0, 2.0, 2.0, 1.0)", 4
)
_HIT_COLUMNS = (
    "m.id, m.item_id, m.source, m.owner, m.ref, m.date, m.sender, m.name, m.caption, m.title,"
    " i.kind, i.mime, i.bytes, i.width, i.height, i.pages, i.preview, i.object_key, i.sha256"
)
_JOIN = "JOIN media_items i ON i.id = m.item_id"


def large_name(sha: str, page: int) -> str:
    """Where page `page` (from 1; a photo has one) of a file's large copy is kept, under the
    large-copies directory."""
    return f"{sha[:2]}/{sha}-{page}.webp"


@dataclass(frozen=True, slots=True)
class MediaRef:
    """One place a file appears."""

    source: str  # "mail" or "chat"
    owner: str  # the mail account id, or the chat id
    ref: str  # the email's provider id, or the chat message's key
    date: datetime
    part: str = ""  # which file of the email or message ("0", "1", or a file name)
    sender: str = ""
    name: str = ""  # the file name
    caption: str = ""
    title: str = ""  # the email's subject, or the chat's name
    body: str = ""  # searchable text about this appearance, before the file's own text


@dataclass(frozen=True, slots=True)
class PhotoMeta:
    """What Photos knows of one photo or video of the owner's library."""

    kind: str  # photo | video | screenshot | screen_recording
    cloud_id: str | None = None  # the same photo on the owner's other devices (PhotoKit)
    subtypes: tuple[str, ...] = ()  # live, panorama, portrait, hdr, slomo, timelapse
    duration: float | None = None  # seconds, for videos
    favorite: bool = False
    people: tuple[str, ...] = ()  # the names the owner gave faces in Photos
    place: str = ""  # Photos' place names, most specific first
    labels: tuple[str, ...] = ()  # Photos' scene labels
    albums: tuple[str, ...] = ()
    frames: tuple[float, ...] = ()  # seconds of each key frame (large copy pages 1..n)
    language: str | None = None  # of the speech, for videos


@dataclass(frozen=True, slots=True)
class PhotoRef:
    """One photo of the library as stored: its row, its item and whether its original is kept."""

    media_id: int
    item_id: int
    sha256: str
    kind: str
    object_key: str | None


@dataclass(frozen=True, slots=True)
class StoredItem:
    id: int
    sha256: str
    kind: str
    mime: str
    bytes: int
    object_key: str | None
    preview: str | None


@dataclass(frozen=True, slots=True)
class MediaQuery:
    text: str | None = None
    source: str | None = None  # mail | chat
    kind: str | None = None  # image | video | audio | pdf | document | other
    owner: str | None = None  # a mailbox id or chat id
    # Only files from these mailboxes / chats (the message's scope); None: no limit.
    mail_owners: tuple[str, ...] | None = None
    chat_owners: tuple[str, ...] | None = None
    sender: str | None = None  # part of a name or address
    after: datetime | None = None
    before: datetime | None = None
    # Whether the owner's photo library may be searched (the message's scope); None: yes.
    photos: bool | None = None
    photo_kind: str | None = None  # photo | video | screenshot | screen_recording
    place: str | None = None  # part of a photo's place names
    people: str | None = None  # part of a name the owner gave a face in Photos


@dataclass(frozen=True, slots=True)
class MediaHit:
    id: int
    item_id: int
    source: str
    owner: str
    ref: str
    date: datetime
    sender: str
    name: str
    caption: str
    title: str
    kind: str
    mime: str
    bytes: int
    width: int | None
    height: int | None
    pages: int | None
    preview: str | None
    stored: bool  # the original is in object storage
    snippet: str = ""
    sha256: str = ""


@dataclass(frozen=True, slots=True)
class FileImages:
    """What the app or the agent can be shown of one file."""

    item_id: int
    kind: str
    preview: str | None  # file name under the previews directory
    large: int  # large copies kept (pages 1..large); 0 when none (yet)


@dataclass(frozen=True, slots=True)
class LargeTodo:
    """An item stored before large copies existed."""

    id: int
    sha256: str
    kind: str
    mime: str
    object_key: str


@dataclass(frozen=True, slots=True)
class MediaSearchResult:
    hits: list[MediaHit]
    total: int
    relaxed: bool = False


@dataclass(frozen=True, slots=True)
class MediaOverview:
    source: str
    kind: str
    files: int
    appearances: int
    bytes: int


class MediaIndex:
    """Thread-safe wrapper around one SQLite connection, like MailIndex."""

    def __init__(self, conn: sqlite3.Connection, *, readonly: bool) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self.readonly = readonly
        self._large_column = False  # see _has_large
        self._photo_table = False  # see _has_photos

    @property
    def _has_large(self) -> bool:
        """Whether the file has the large-copy column: the web service may have opened it
        before the sync job upgraded it, so it looks again until it sees the column."""
        if not self._large_column:
            with self._lock:
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            self._large_column = version >= 2
        return self._large_column

    @property
    def _has_photos(self) -> bool:
        """Whether the file has the photo_meta table (as _has_large, for schema 3)."""
        if not self._photo_table:
            with self._lock:
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            self._photo_table = version >= 3
        return self._photo_table

    @classmethod
    def open(cls, path: Path) -> MediaIndex:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        share_with_group(path)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        add_functions(conn)
        try:
            migrate(conn, _MIGRATIONS)
        except BaseException:
            conn.close()
            raise
        return cls(conn, readonly=False)

    @classmethod
    def open_readonly(cls, path: Path) -> MediaIndex | None:
        """None when there is no media yet, or the file cannot be read."""
        try:
            if not path.exists():
                return None
        except OSError as exc:
            logger.warning("media index not accessible", exc_info=exc)
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False
            )
            conn.execute("PRAGMA busy_timeout=10000")
            add_functions(conn)
            if conn.execute("PRAGMA user_version").fetchone()[0] < _READABLE_VERSION:
                conn.close()
                return None
            conn.execute("SELECT 1 FROM media LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            logger.warning("media index unreadable", exc_info=exc)
            return None
        return cls(conn, readonly=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        if self.readonly:
            raise RuntimeError("the media index is open read-only")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _read(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cursor = self._conn.execute(sql, tuple(params))
            cursor.row_factory = sqlite3.Row
            return cursor.fetchall()

    # ----- writing -----

    def item(self, sha256: str) -> StoredItem | None:
        rows = self._read("SELECT * FROM media_items WHERE sha256 = ?", (sha256,))
        return _item(rows[0]) if rows else None

    def add_item(
        self,
        *,
        sha256: str,
        kind: str,
        mime: str,
        size: int,
        width: int | None,
        height: int | None,
        pages: int | None,
        object_key: str | None,
        preview: str | None,
        text: str,
        large: int = 0,
    ) -> int:
        with self._write() as conn:
            return int(
                conn.execute(
                    "INSERT INTO media_items (sha256, kind, mime, bytes, width, height, pages,"
                    " object_key, preview, text, created_at, large)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (
                        sha256,
                        kind,
                        mime,
                        size,
                        width,
                        height,
                        pages,
                        object_key,
                        preview,
                        text,
                        _now_ms(),
                        large,
                    ),
                ).fetchone()[0]
            )

    def large_todo(self, limit: int) -> list[LargeTodo]:
        """Photos and PDFs with an original in storage and no large copies made yet, newest
        first. Items that cannot have any (no original kept, other kinds) are marked first."""
        with self._write() as conn:
            conn.execute(
                "UPDATE media_items SET large = 0 WHERE large IS NULL"
                " AND (object_key IS NULL OR kind NOT IN ('image', 'pdf'))"
            )
        rows = self._read(
            "SELECT id, sha256, kind, mime, object_key FROM media_items"
            " WHERE large IS NULL ORDER BY id DESC LIMIT ?",
            (max(1, limit),),
        )
        return [
            LargeTodo(row["id"], row["sha256"], row["kind"], row["mime"], row["object_key"])
            for row in rows
        ]

    def large_pending(self) -> int:
        if not self._has_large:
            return 0
        rows = self._read(
            "SELECT COUNT(*) AS n FROM media_items WHERE large IS NULL"
            " AND object_key IS NOT NULL AND kind IN ('image', 'pdf')"
        )
        return int(rows[0]["n"])

    def set_large(self, item_id: int, count: int) -> None:
        with self._write() as conn:
            conn.execute("UPDATE media_items SET large = ? WHERE id = ?", (count, item_id))

    def add_ref(self, item_id: int, ref: MediaRef) -> int:
        """Record where a file appears (replacing an earlier row for the same place)."""
        name = sanitize_line(ref.name, 200)
        caption = sanitize_line(ref.caption, 1000)
        title = sanitize_line(ref.title, 300)
        sender = sanitize_line(ref.sender, 200)
        with self._write() as conn:
            text = conn.execute("SELECT text FROM media_items WHERE id = ?", (item_id,)).fetchone()
            body = "\n".join(part for part in (ref.body.strip(), text[0] if text else "") if part)
            conn.execute(
                "DELETE FROM media WHERE source = ? AND owner = ? AND ref = ? AND part = ?",
                (ref.source, ref.owner, ref.ref, ref.part),
            )
            rowid = conn.execute(
                "INSERT INTO media (item_id, source, owner, ref, part, date, sender, name,"
                " caption, title, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (
                    item_id,
                    ref.source,
                    ref.owner,
                    ref.ref,
                    ref.part,
                    to_ms(ref.date),
                    sender,
                    name,
                    caption,
                    title,
                    body,
                ),
            ).fetchone()[0]
            pairs = cjk_pairs(f"{name} {caption} {title} {sender} {body}")
            if pairs:
                conn.execute("INSERT INTO media_cjk (rowid, text) VALUES (?, ?)", (rowid, pairs))
        return int(rowid)

    def set_photo_meta(self, media_id: int, meta: PhotoMeta) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO photo_meta (media_id, cloud_id, kind, subtypes, duration,"
                " favorite, people, place, labels, albums, frames, language)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    media_id,
                    meta.cloud_id,
                    meta.kind,
                    " ".join(meta.subtypes),
                    meta.duration,
                    int(meta.favorite),
                    ", ".join(meta.people),
                    meta.place,
                    ", ".join(meta.labels),
                    ", ".join(meta.albums),
                    " ".join(f"{t:g}" for t in meta.frames),
                    meta.language,
                ),
            )

    def photo_metas(self, media_ids: Iterable[int]) -> dict[int, PhotoMeta]:
        ids = list(dict.fromkeys(media_ids))
        if not ids or not self._has_photos:
            return {}
        rows = self._read(
            f"SELECT * FROM photo_meta WHERE media_id IN ({', '.join('?' * len(ids))})", ids
        )
        return {row["media_id"]: _photo_meta(row) for row in rows}

    def photo(self, ref: str) -> PhotoRef | None:
        """The stored photo with this Photos id, if any."""
        rows = self._read(
            "SELECT m.id, m.item_id, i.sha256, i.kind, i.object_key FROM media m"
            f" {_JOIN} WHERE m.source = ? AND m.owner = ? AND m.ref = ?",
            (PHOTOS_SOURCE, PHOTOS_OWNER, ref),
        )
        if not rows:
            return None
        row = rows[0]
        return PhotoRef(row["id"], row["item_id"], row["sha256"], row["kind"], row["object_key"])

    def photos_without_original(self, limit: int = 1_000_000) -> list[tuple[str, str]]:
        """(Photos id, kind) of the library's photos whose original is not in storage yet,
        newest first."""
        rows = self._read(
            f"SELECT m.ref, i.kind FROM media m {_JOIN} WHERE m.source = ? AND m.owner = ?"
            " AND i.object_key IS NULL ORDER BY m.date DESC LIMIT ?",
            (PHOTOS_SOURCE, PHOTOS_OWNER, limit),
        )
        return [(row["ref"], row["kind"]) for row in rows]

    def set_object_key(self, item_id: int, object_key: str | None) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE media_items SET object_key = ? WHERE id = ?", (object_key, item_id)
            )

    def move_object_key(self, from_item: int, to_item: int) -> None:
        """An edited photo's new item takes over the original kept for the old one."""
        with self._write() as conn:
            row = conn.execute(
                "SELECT object_key FROM media_items WHERE id = ?", (from_item,)
            ).fetchone()
            if row is None or row[0] is None or from_item == to_item:
                return
            conn.execute("UPDATE media_items SET object_key = NULL WHERE id = ?", (from_item,))
            conn.execute(
                "UPDATE media_items SET object_key = ? WHERE id = ? AND object_key IS NULL",
                (row[0], to_item),
            )

    def has_refs(self, source: str, owner: str, ref: str) -> bool:
        return bool(
            self._read(
                "SELECT 1 FROM media WHERE source = ? AND owner = ? AND ref = ? LIMIT 1",
                (source, owner, ref),
            )
        )

    def remove_refs(self, source: str, owner: str, refs: Iterable[str] | None = None) -> int:
        """Forget where files appeared: these emails or messages, or all of the owner's."""
        with self._write() as conn:
            if refs is None:
                cursor = conn.execute(
                    "DELETE FROM media WHERE source = ? AND owner = ?", (source, owner)
                )
            else:
                cursor = conn.executemany(
                    "DELETE FROM media WHERE source = ? AND owner = ? AND ref = ?",
                    [(source, owner, ref) for ref in refs],
                )
            return max(cursor.rowcount, 0)

    def owners(self, source: str) -> set[str]:
        rows = self._read("SELECT DISTINCT owner FROM media WHERE source = ?", (source,))
        rows += (
            self._read("SELECT DISTINCT account_id AS owner FROM mail_done")
            if source == "mail"
            else []
        )
        return {row["owner"] for row in rows}

    def refs(self, source: str, owner: str) -> set[str]:
        rows = self._read(
            "SELECT DISTINCT ref FROM media WHERE source = ? AND owner = ?", (source, owner)
        )
        return {row["ref"] for row in rows}

    def mail_done(self, account_id: str) -> set[str]:
        rows = self._read("SELECT provider_id FROM mail_done WHERE account_id = ?", (account_id,))
        return {row["provider_id"] for row in rows}

    def mark_mail_done(self, account_id: str, provider_ids: Iterable[str]) -> None:
        now = _now_ms()
        with self._write() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO mail_done (account_id, provider_id, done_at)"
                " VALUES (?, ?, ?)",
                [(account_id, pid, now) for pid in provider_ids],
            )

    def forget_mail(self, account_id: str, provider_ids: Iterable[str] | None = None) -> int:
        """Forget emails (or a whole mailbox): their files' rows and the done marks."""
        ids = None if provider_ids is None else list(provider_ids)
        removed = self.remove_refs("mail", account_id, ids)
        with self._write() as conn:
            if ids is None:
                conn.execute("DELETE FROM mail_done WHERE account_id = ?", (account_id,))
            else:
                conn.executemany(
                    "DELETE FROM mail_done WHERE account_id = ? AND provider_id = ?",
                    [(account_id, pid) for pid in ids],
                )
        return removed

    def orphans(self) -> list[StoredItem]:
        """Items no email or message points to any more."""
        rows = self._read(
            "SELECT * FROM media_items i WHERE NOT EXISTS"
            " (SELECT 1 FROM media m WHERE m.item_id = i.id)"
        )
        return [_item(row) for row in rows]

    def delete_items(self, ids: Iterable[int]) -> None:
        with self._write() as conn:
            conn.executemany("DELETE FROM media_items WHERE id = ?", [(i,) for i in ids])

    def optimize(self) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO media_fts(media_fts) VALUES ('optimize')")
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    # ----- reading -----

    def search(
        self, query: MediaQuery, *, sort: str = "relevance", limit: int = 10
    ) -> MediaSearchResult:
        limit = max(1, min(limit, 50))
        where, params = _filters(query)
        if not query.text:
            order = "m.date ASC" if sort == "oldest" else "m.date DESC"
            rows = self._read(
                f"SELECT {_HIT_COLUMNS}, substr(m.body, 1, 240) AS snip FROM media m {_JOIN}"
                f" {where_sql(where)} ORDER BY {order} LIMIT ?",
                [*params, limit],
            )
            total = self._count(f"FROM media m {_JOIN} {where_sql(where)}", params)
            return MediaSearchResult([_hit(row) for row in rows], total)
        plan = TextPlan.build(query.text, tables=MEDIA_TABLES)
        if plan is None:
            return MediaSearchResult([], 0)
        relaxed = False
        total = self._count(
            f"{plan.source} {_JOIN} {where_sql([*plan.where, *where])}", [*plan.params, *params]
        )
        if total == 0:
            loose = TextPlan.build(query.text, any_word=True, tables=MEDIA_TABLES)
            if loose is not None and loose != plan:
                loose_total = self._count(
                    f"{loose.source} {_JOIN} {where_sql([*loose.where, *where])}",
                    [*loose.params, *params],
                )
                if loose_total:
                    plan, total, relaxed = loose, loose_total, True
        if total == 0:
            return MediaSearchResult([], 0)
        order = {"newest": "m.date DESC", "oldest": "m.date ASC"}.get(
            sort, f"{plan.rank}, m.date DESC"
        )
        # Without a word-index snippet, cut one from the caption and the file's text.
        snip = "trim(m.caption || ' ' || m.body)" if plan.snippet == "m.body" else plan.snippet
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, {snip} AS snip {plan.source} {_JOIN}"
            f" {where_sql([*plan.where, *where])} ORDER BY {order} LIMIT ?",
            [*plan.params, *params, limit],
        )
        hits = [_hit(row) for row in rows]
        if plan.snippet == "m.body":
            hits = [replace(h, snippet=cjk_snippet(h.snippet, plan.cjk_words)) for h in hits]
        return MediaSearchResult(hits, total, relaxed)

    def get(self, media_id: int) -> tuple[MediaHit, str] | None:
        """One appearance and the text found in its file."""
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip, i.text FROM media m {_JOIN} WHERE m.id = ?",
            (media_id,),
        )
        if not rows:
            return None
        return _hit(rows[0]), rows[0]["text"]

    def photo_counts(self) -> dict[str, tuple[int, int]]:
        """{photo kind: (items, originals kept in storage)} of the photo library."""
        if not self._has_photos:
            return {}
        rows = self._read(
            "SELECT p.kind, COUNT(*) AS n, SUM(i.object_key IS NOT NULL) AS kept"
            f" FROM media m {_JOIN} JOIN photo_meta p ON p.media_id = m.id"
            " WHERE m.source = ? GROUP BY p.kind",
            (PHOTOS_SOURCE,),
        )
        return {row["kind"]: (int(row["n"]), int(row["kept"] or 0)) for row in rows}

    # ----- search by meaning (semantic/media_pass.py) -----

    def row_count(self) -> int:
        return int(self._read("SELECT COUNT(*) AS n FROM media")[0]["n"])

    def embedding_ids(self) -> list[tuple[int, int]]:
        """(id, date ms) of every appearance of a file: cheap, read every run."""
        return [(row[0], row[1]) for row in self._read("SELECT id, date FROM media")]

    def embedding_texts(self, ids: list[int]) -> dict[int, tuple[str, str, str]]:
        """{id: (title, "name, sender, caption" line, body)}. The body already holds what
        Photos knows (place, labels) and the file's text."""
        out: dict[int, tuple[str, str, str]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = self._read(
                "SELECT id, title, name, sender, caption, body FROM media"
                f" WHERE id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
            for row in rows:
                line = " · ".join(
                    part for part in (row["name"], row["sender"], row["caption"]) if part
                )
                out[row["id"]] = (row["title"], line, row["body"])
        return out

    def ids_matching(self, query: MediaQuery) -> list[int] | None:
        """Ids of the appearances the filters (and keywords, if any) allow. None when the
        query has no filter and no keywords: every one."""
        where, params = _filters(query)
        source = f"FROM media m {_JOIN}"
        if query.text:
            plan = TextPlan.build(query.text, tables=MEDIA_TABLES)
            if plan is None:
                return []
            source = f"{plan.source} {_JOIN}"
            where, params = [*plan.where, *where], [*plan.params, *params]
        elif not where:
            return None
        return [row[0] for row in self._read(f"SELECT m.id {source} {where_sql(where)}", params)]

    def hits_by_ids(self, ids: list[int], limit: int) -> list[MediaHit]:
        """These appearances as search hits, in the given order."""
        ids = ids[: max(1, min(limit, 50))]
        if not ids:
            return []
        position = {media_id: i for i, media_id in enumerate(ids)}
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, trim(substr(m.caption || ' ' || m.body, 1, 240)) AS snip"
            f" FROM media m {_JOIN} WHERE m.id IN ({','.join('?' * len(ids))})",
            ids,
        )
        rows.sort(key=lambda row: position[row["id"]])
        return [_hit(row) for row in rows]

    def for_ref(self, source: str, owner: str, ref: str) -> list[MediaHit]:
        """The files of one email or chat message."""
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip FROM media m {_JOIN}"
            " WHERE m.source = ? AND m.owner = ? AND m.ref = ? ORDER BY m.part",
            (source, owner, ref),
        )
        return [_hit(row) for row in rows]

    def images(self, *, sha256: str | None = None, item_id: int | None = None) -> FileImages | None:
        """The preview and large copies of a file that still appears somewhere (by its hash,
        as a saved reply names it, or by item id). None once nothing points to it."""
        if sha256 is None and item_id is None:
            return None
        large = "i.large" if self._has_large else "0"
        where, param = ("i.sha256 = ?", sha256) if sha256 is not None else ("i.id = ?", item_id)
        rows = self._read(
            f"SELECT i.id, i.kind, i.preview, {large} AS large FROM media_items i"
            f" WHERE {where} AND EXISTS (SELECT 1 FROM media m WHERE m.item_id = i.id)",
            (param,),
        )
        if not rows:
            return None
        row = rows[0]
        return FileImages(row["id"], row["kind"], row["preview"], int(row["large"] or 0))

    def chat_files(self, owner: str, start: datetime, end: datetime) -> list[MediaHit]:
        """The files of one chat sent between two times (inclusive), in the order sent."""
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip FROM media m {_JOIN}"
            " WHERE m.source = 'chat' AND m.owner = ? AND m.date BETWEEN ? AND ?"
            " ORDER BY m.date, m.id",
            (owner, to_ms(start) - 1, to_ms(end) + 1),  # to_ms truncates: keep the ends
        )
        return [_hit(row) for row in rows]

    def overview(self) -> list[MediaOverview]:
        rows = self._read(
            "SELECT source, kind, COUNT(*) AS files, SUM(n) AS n, SUM(bytes) AS size FROM"
            " (SELECT m.source, i.kind, i.bytes, COUNT(*) AS n"
            f"  FROM media m {_JOIN} GROUP BY m.source, i.id)"
            " GROUP BY source, kind ORDER BY source, files DESC"
        )
        return [
            MediaOverview(row["source"], row["kind"], row["files"], row["n"], row["size"])
            for row in rows
        ]

    def _count(self, source_where: str, params: Iterable[Any]) -> int:
        return int(self._read(f"SELECT COUNT(*) AS n {source_where}", params)[0]["n"])


def _filters(query: MediaQuery) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if query.source:
        where.append("m.source = ?")
        params.append(query.source)
    if query.kind:
        where.append("i.kind = ?")
        params.append(query.kind)
    if query.owner:
        where.append("m.owner = ?")
        params.append(query.owner)
    if query.mail_owners is not None or query.chat_owners is not None or query.photos is not None:
        allowed: list[str] = []
        for source, owners in (("mail", query.mail_owners), ("chat", query.chat_owners)):
            if owners is None:
                allowed.append(f"m.source = '{source}'")
            elif owners:
                allowed.append(
                    f"(m.source = '{source}' AND m.owner IN ({', '.join('?' * len(owners))}))"
                )
                params.extend(owners)
        if query.photos is not False:
            allowed.append(f"m.source = '{PHOTOS_SOURCE}'")
        where.append("(" + (" OR ".join(allowed) or "0") + ")")
    photo_where: list[str] = []
    if query.photo_kind:
        photo_where.append("p.kind = ?")
        params.append(query.photo_kind)
    if query.place and query.place.strip():
        photo_where.append("sift_fold(p.place) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(fold(query.place.strip()))}%")
    if query.people and query.people.strip():
        photo_where.append("sift_fold(p.people) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(fold(query.people.strip()))}%")
    if photo_where:
        where.append(
            "EXISTS (SELECT 1 FROM photo_meta p WHERE p.media_id = m.id AND "
            + " AND ".join(photo_where)
            + ")"
        )
    if query.sender and query.sender.strip():
        where.append("sift_fold(m.sender) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(fold(query.sender.strip()))}%")
    if query.after is not None:
        where.append("m.date >= ?")
        params.append(to_ms(query.after))
    if query.before is not None:
        where.append("m.date < ?")
        params.append(to_ms(query.before))
    return where, params


def _item(row: sqlite3.Row) -> StoredItem:
    return StoredItem(
        id=row["id"],
        sha256=row["sha256"],
        kind=row["kind"],
        mime=row["mime"],
        bytes=row["bytes"],
        object_key=row["object_key"],
        preview=row["preview"],
    )


def _photo_meta(row: sqlite3.Row) -> PhotoMeta:
    def listed(value: str | None) -> tuple[str, ...]:
        return tuple(part.strip() for part in (value or "").split(",") if part.strip())

    frames: list[float] = []
    for part in (row["frames"] or "").split():
        try:
            frames.append(float(part))
        except ValueError:
            continue
    return PhotoMeta(
        kind=row["kind"],
        cloud_id=row["cloud_id"],
        subtypes=tuple((row["subtypes"] or "").split()),
        duration=row["duration"],
        favorite=bool(row["favorite"]),
        people=listed(row["people"]),
        place=row["place"] or "",
        labels=listed(row["labels"]),
        albums=listed(row["albums"]),
        frames=tuple(frames),
        language=row["language"],
    )


def _hit(row: sqlite3.Row) -> MediaHit:
    return MediaHit(
        id=row["id"],
        item_id=row["item_id"],
        source=row["source"],
        owner=row["owner"],
        ref=row["ref"],
        date=from_ms(row["date"]) or datetime.fromtimestamp(0, UTC),
        sender=row["sender"],
        name=row["name"],
        caption=row["caption"],
        title=row["title"],
        kind=row["kind"],
        mime=row["mime"],
        bytes=row["bytes"],
        width=row["width"],
        height=row["height"],
        pages=row["pages"],
        preview=row["preview"],
        stored=row["object_key"] is not None,
        snippet=" ".join((row["snip"] or "").split()),
        sha256=row["sha256"],
    )


def _now_ms() -> int:
    return int(time.time() * 1000)
