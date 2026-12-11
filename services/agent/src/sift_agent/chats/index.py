"""SQLite index of the imported chats (chats.db, next to the mail index).

The writer is `import-chat` (run as the sift-sync user, like the mail sync); the web
service reads it. An import replaces the whole chat: an export is the full history, and
exports carry no message ids to match on.

Search runs over stretches of conversation ("chunks": messages in a row without a long
pause), since one chat message is often too short to find on its own. Counting runs over
single messages, with exact SQL. Text is sanitized on the way in, as for email: links
reduced to their domain, one-time codes masked.

The owner can give a chat a note saying what it is for ("fruit market ads", "climbing
partners"), with `make chat-note`. Notes live in their own table, so a re-import keeps them;
the note goes with the chat's name into what search by meaning embeds, and into list_chats.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Literal

from ..mail.index import (
    MAX_GROUPS,
    FtsTables,
    TextPlan,
    add_functions,
    cjk_pairs,
    cjk_snippet,
    escape_like,
    fold,
    from_ms,
    migrate,
    period,
    share_with_group,
    to_ms,
    where_sql,
)
from ..mail.sanitize import sanitize_line, sanitize_text
from .model import ChatMessage

logger = logging.getLogger(__name__)

MESSAGE_MAX_CHARS = 4_000
CHUNK_GAP = timedelta(minutes=45)  # a longer pause starts a new stretch of conversation
CHUNK_MAX_MESSAGES = 40
CHUNK_MAX_CHARS = 2_500

ChatGroupBy = Literal["none", "year", "month", "week", "day", "sender", "chat"]

_SCHEMA_V1 = """
CREATE TABLE chats (
    id TEXT PRIMARY KEY,
    app TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    is_group INTEGER NOT NULL DEFAULT 0,
    me TEXT,
    imported_at INTEGER NOT NULL
);
CREATE TABLE chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    date INTEGER NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    is_from_me INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'text',
    body TEXT NOT NULL DEFAULT '',
    UNIQUE (chat_id, seq)
);
CREATE INDEX chat_messages_by_date ON chat_messages(date);
CREATE TABLE chat_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    first_seq INTEGER NOT NULL,
    last_seq INTEGER NOT NULL,
    start_date INTEGER NOT NULL,
    end_date INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    senders TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT ''
);
CREATE INDEX chat_chunks_by_chat ON chat_chunks(chat_id, first_seq);
CREATE INDEX chat_chunks_by_date ON chat_chunks(start_date);
CREATE VIRTUAL TABLE chat_fts USING fts5(
    title, senders, body, content='chat_chunks', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER chat_fts_insert AFTER INSERT ON chat_chunks BEGIN
    INSERT INTO chat_fts(rowid, title, senders, body)
    VALUES (new.id, new.title, new.senders, new.body);
END;
CREATE TRIGGER chat_fts_delete AFTER DELETE ON chat_chunks BEGIN
    INSERT INTO chat_fts(chat_fts, rowid, title, senders, body)
    VALUES ('delete', old.id, old.title, old.senders, old.body);
END;
CREATE VIRTUAL TABLE chat_cjk USING fts5(text, tokenize='unicode61 remove_diacritics 0');
CREATE TRIGGER chat_cjk_delete AFTER DELETE ON chat_chunks BEGIN
    DELETE FROM chat_cjk WHERE rowid = old.id;
END;
"""

# No foreign key: a re-import deletes and stores the chat again, and its note stays.
_SCHEMA_V2 = """
CREATE TABLE chat_notes (
    chat_id TEXT PRIMARY KEY,
    note TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

# A history (the owner's activity in an app: chats/model.py) rather than a conversation.
_SCHEMA_V3 = """
ALTER TABLE chats ADD COLUMN history INTEGER NOT NULL DEFAULT 0;
"""

_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3)
# The web service reads an index the writer (import-chat, chat-note) has not migrated yet:
# it waits only for the first version, and an older index simply has no notes or histories.
_MIN_READ_VERSION = 1
NOTE_MAX_CHARS = 300
# bm25 weights: the chat's name, the senders, the messages
CHAT_TABLES = FtsTables(
    "chat_chunks", "chat_fts", "chat_cjk", "bm25(chat_fts, 3.0, 2.0, 1.0)", 2, date="start_date"
)
_HIT_COLUMNS = (
    "m.id, m.chat_id, m.first_seq, m.last_seq, m.start_date, m.end_date, m.title, m.senders,"
    " (SELECT app FROM chats c WHERE c.id = m.chat_id) AS app"
)


@dataclass(frozen=True, slots=True)
class ChatQuery:
    text: str | None = None
    chat: str | None = None  # a chat id, or part of a chat's name
    app: str | None = None
    apps: tuple[str, ...] | None = None  # only these apps (the message's scope)
    sender: str | None = None  # part of a sender's name
    after: datetime | None = None  # inclusive
    before: datetime | None = None  # exclusive
    from_me: bool | None = None  # counting only


@dataclass(frozen=True, slots=True)
class ChatHit:
    id: int  # the chunk
    chat_id: str
    app: str
    title: str
    start: datetime
    end: datetime
    senders: list[str]
    snippet: str
    messages: int


@dataclass(frozen=True, slots=True)
class ChatSearchResult:
    hits: list[ChatHit]
    total: int
    relaxed: bool = False


@dataclass(frozen=True, slots=True)
class StoredMessage:
    seq: int
    date: datetime
    sender: str
    from_me: bool
    kind: str
    text: str


@dataclass(frozen=True, slots=True)
class ChatPassage:
    hit: ChatHit
    messages: list[StoredMessage]
    earlier: tuple[int, datetime] | None  # the stretch before this one, and when it starts
    later: tuple[int, datetime] | None


@dataclass(frozen=True, slots=True)
class ChatCount:
    total: int
    first: datetime | None
    last: datetime | None
    groups: list[tuple[str, int]] = field(default_factory=list)
    groups_truncated: bool = False


@dataclass(frozen=True, slots=True)
class ChatOverview:
    id: str
    app: str
    title: str
    is_group: bool
    me: str | None
    messages: int
    senders: int
    oldest: datetime | None
    newest: datetime | None
    imported_at: datetime | None
    note: str = ""  # the owner's own words on what the chat is for
    history: bool = False  # the owner's activity in an app (chats/model.py)


@dataclass(frozen=True, slots=True)
class ImportResult:
    messages: int
    chunks: int
    replaced: int  # messages the chat held before


class ChatIndex:
    """Thread-safe wrapper around one SQLite connection, like MailIndex."""

    def __init__(self, conn: sqlite3.Connection, *, readonly: bool) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self.readonly = readonly

    @classmethod
    def open(cls, path: Path) -> ChatIndex:
        """Open for writing (import-chat). Creates and migrates the database; group-shared
        like the mail index (see MailIndex.open)."""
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
    def open_readonly(cls, path: Path) -> ChatIndex | None:
        """None when no chat was imported yet, or the file cannot be read."""
        try:
            if not path.exists():
                return None
        except OSError as exc:
            logger.warning("chat index not accessible", exc_info=exc)
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False
            )
            conn.execute("PRAGMA busy_timeout=10000")
            add_functions(conn)
            if conn.execute("PRAGMA user_version").fetchone()[0] < _MIN_READ_VERSION:
                conn.close()
                return None
            conn.execute("SELECT 1 FROM chats LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            logger.warning("chat index unreadable", exc_info=exc)
            return None
        return cls(conn, readonly=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        if self.readonly:
            raise RuntimeError("the chat index is open read-only")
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

    def replace_chat(
        self,
        chat_id: str,
        *,
        app: str,
        title: str,
        is_group: bool,
        me: str | None,
        messages: Sequence[ChatMessage],
        history: bool = False,
    ) -> ImportResult:
        """Store a chat, replacing what an earlier import of it stored."""
        title = sanitize_line(title, 200)
        rows = [
            (
                seq,
                to_ms(m.date),
                sanitize_line(m.sender, 200),
                int(bool(me) and m.sender == me),
                m.kind,
                sanitize_text(m.text, MESSAGE_MAX_CHARS, history=False),
            )
            for seq, m in enumerate(sorted(messages, key=lambda m: m.date), start=1)
        ]
        spans = chunk_spans([(r[1], r[4], len(r[5])) for r in rows])
        with self._write() as conn:
            replaced = conn.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()[0]
            conn.execute("DELETE FROM chat_chunks WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
            conn.execute(
                "INSERT INTO chats (id, app, title, is_group, me, imported_at, history)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (chat_id, app, title, int(is_group and not history), me, _now_ms(), int(history)),
            )
            conn.executemany(
                "INSERT INTO chat_messages (chat_id, seq, date, sender, is_from_me, kind, body)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(chat_id, *row) for row in rows],
            )
            for first, last in spans:
                part = rows[first : last + 1]
                said = [r for r in part if r[4] == "text" and r[5]]
                senders = list(dict.fromkeys(r[2] for r in part if r[2] and r[4] != "system"))
                body = "\n".join(f"{r[2]}: {r[5]}" for r in said)
                rowid = conn.execute(
                    "INSERT INTO chat_chunks (chat_id, first_seq, last_seq, start_date, end_date,"
                    " title, senders, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                    (
                        chat_id,
                        part[0][0],
                        part[-1][0],
                        part[0][1],
                        part[-1][1],
                        title,
                        ", ".join(senders),
                        body,
                    ),
                ).fetchone()[0]
                pairs = cjk_pairs(f"{title} {' '.join(senders)} {body}")
                if pairs:
                    conn.execute("INSERT INTO chat_cjk (rowid, text) VALUES (?, ?)", (rowid, pairs))
        return ImportResult(messages=len(rows), chunks=len(spans), replaced=int(replaced))

    def remove_chat(self, chat_id: str) -> int:
        with self._write() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE chat_id = ?", (chat_id,)
            ).fetchone()[0]
            conn.execute("DELETE FROM chat_chunks WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
            conn.execute("DELETE FROM chat_notes WHERE chat_id = ?", (chat_id,))
        return int(count)

    def set_note(self, chat_id: str, note: str) -> str | None:
        """Store the owner's note on a chat ("" removes it); the note as stored, or None
        when no such chat was imported."""
        note = sanitize_line(note, NOTE_MAX_CHARS)
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,)).fetchone() is None:
                return None
            if note:
                conn.execute(
                    "INSERT OR REPLACE INTO chat_notes (chat_id, note, updated_at)"
                    " VALUES (?, ?, ?)",
                    (chat_id, note, _now_ms()),
                )
            else:
                conn.execute("DELETE FROM chat_notes WHERE chat_id = ?", (chat_id,))
        return note

    def optimize(self) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO chat_fts(chat_fts) VALUES ('optimize')")
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    # ----- reading -----

    def known_me(self, app: str) -> list[str]:
        """The owner's names in earlier imports of this app, most used first."""
        rows = self._read(
            "SELECT me, COUNT(*) AS n FROM chats WHERE app = ? AND me IS NOT NULL"
            " GROUP BY me ORDER BY n DESC",
            (app,),
        )
        return [row["me"] for row in rows]

    def chat_names(self) -> dict[str, str]:
        rows = self._read("SELECT id, title FROM chats ORDER BY imported_at")
        return {row["id"]: row["title"] for row in rows}

    def notes(self) -> dict[str, str]:
        """{chat id: note}. Empty while the writer has not added the notes table yet."""
        try:
            rows = self._read("SELECT chat_id, note FROM chat_notes")
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return {}
        return {row["chat_id"]: row["note"] for row in rows}

    def chat_heads(self) -> dict[str, str]:
        """{chat id: what heads each of its embedded stretches}: the name and the note."""
        notes = self.notes()
        return {
            chat_id: chat_head(title, notes.get(chat_id, ""))
            for chat_id, title in self.chat_names().items()
        }

    def chunks_of(self, chat_ids: Sequence[str]) -> list[int]:
        """Ids of these chats' stretches of conversation."""
        out: list[int] = []
        for start in range(0, len(chat_ids), 500):
            part = list(chat_ids[start : start + 500])
            rows = self._read(
                f"SELECT id FROM chat_chunks WHERE chat_id IN ({','.join('?' * len(part))})",
                part,
            )
            out += [row[0] for row in rows]
        return out

    def chunk_counts(self) -> dict[str, int]:
        """{chat id: how many stretches of conversation it has}."""
        rows = self._read("SELECT chat_id, COUNT(*) AS n FROM chat_chunks GROUP BY chat_id")
        return {row["chat_id"]: row["n"] for row in rows}

    def chats_of(self, chunk_ids: Sequence[int]) -> dict[int, str]:
        """{stretch id: its chat's id}."""
        out: dict[int, str] = {}
        for start in range(0, len(chunk_ids), 500):
            part = list(chunk_ids[start : start + 500])
            rows = self._read(
                f"SELECT id, chat_id FROM chat_chunks WHERE id IN ({','.join('?' * len(part))})",
                part,
            )
            out.update({row[0]: row[1] for row in rows})
        return out

    def overview(self) -> list[ChatOverview]:
        rows = self._read(
            "SELECT c.*, COUNT(m.id) AS n, COUNT(DISTINCT nullif(m.sender, '')) AS senders,"
            " MIN(m.date) AS oldest, MAX(m.date) AS newest"
            " FROM chats c LEFT JOIN chat_messages m ON m.chat_id = c.id"
            " GROUP BY c.id ORDER BY newest DESC"
        )
        notes = self.notes()
        return [
            ChatOverview(
                id=row["id"],
                app=row["app"],
                title=row["title"],
                is_group=bool(row["is_group"]),
                me=row["me"],
                messages=row["n"],
                senders=row["senders"],
                oldest=from_ms(row["oldest"]),
                newest=from_ms(row["newest"]),
                imported_at=from_ms(row["imported_at"]),
                note=notes.get(row["id"], ""),
                history="history" in row.keys() and bool(row["history"]),
            )
            for row in rows
        ]

    def search(
        self, query: ChatQuery, *, sort: str = "relevance", limit: int = 10
    ) -> ChatSearchResult:
        limit = max(1, min(limit, 50))
        where, params = _chunk_filters(query)
        if not query.text:
            order = "m.start_date ASC" if sort == "oldest" else "m.start_date DESC"
            rows = self._read(
                f"SELECT {_HIT_COLUMNS}, substr(m.body, 1, 240) AS snip FROM chat_chunks m"
                f" {where_sql(where)} ORDER BY {order} LIMIT ?",
                [*params, limit],
            )
            total = self._count(f"FROM chat_chunks m {where_sql(where)}", params)
            return ChatSearchResult([_hit(row) for row in rows], total)
        plan = TextPlan.build(query.text, tables=CHAT_TABLES)
        if plan is None:
            return ChatSearchResult([], 0)
        relaxed = False
        total = self._count(
            f"{plan.source} {where_sql([*plan.where, *where])}", [*plan.params, *params]
        )
        if total == 0:
            loose = TextPlan.build(query.text, any_word=True, tables=CHAT_TABLES)
            if loose is not None and loose != plan:
                loose_where = where_sql([*loose.where, *where])
                loose_total = self._count(f"{loose.source} {loose_where}", [*loose.params, *params])
                if loose_total:
                    plan, total, relaxed = loose, loose_total, True
        if total == 0:
            return ChatSearchResult([], 0)
        order = {"newest": "m.start_date DESC", "oldest": "m.start_date ASC"}.get(
            sort, f"{plan.rank}, m.start_date DESC"
        )
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, {plan.snippet} AS snip {plan.source}"
            f" {where_sql([*plan.where, *where])} ORDER BY {order} LIMIT ?",
            [*plan.params, *params, limit],
        )
        hits = [_hit(row) for row in rows]
        if plan.snippet == "m.body":
            hits = [replace(h, snippet=cjk_snippet(h.snippet, plan.cjk_words)) for h in hits]
        return ChatSearchResult(hits, total, relaxed)

    # ----- search by meaning (semantic/) -----

    def chunk_count(self) -> int:
        return int(self._read("SELECT COUNT(*) AS n FROM chat_chunks")[0]["n"])

    def embedding_ids(self) -> list[tuple[int, int]]:
        """(id, start date ms) of every stretch of conversation: cheap, read every run."""
        return [(row[0], row[1]) for row in self._read("SELECT id, start_date FROM chat_chunks")]

    def embedding_texts(self, ids: list[int]) -> dict[int, tuple[str, str, str]]:
        """{id: (chat name and note, senders, "Name: text" lines)}."""
        notes = self.notes()
        out: dict[int, tuple[str, str, str]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = self._read(
                "SELECT id, chat_id, title, senders, body FROM chat_chunks"
                f" WHERE id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
            out.update(
                {row[0]: (chat_head(row[2], notes.get(row[1], "")), row[3], row[4]) for row in rows}
            )
        return out

    def ids_matching(self, query: ChatQuery) -> list[int] | None:
        """Ids of the stretches the filters (and keywords, if any) allow. None when the
        query has no filter and no keywords: every stretch."""
        where, params = _chunk_filters(query)
        source = "FROM chat_chunks m"
        if query.text:
            plan = TextPlan.build(query.text, tables=CHAT_TABLES)
            if plan is None:
                return []
            source, where, params = plan.source, [*plan.where, *where], [*plan.params, *params]
        elif not where:
            return None
        return [row[0] for row in self._read(f"SELECT m.id {source} {where_sql(where)}", params)]

    def hits_by_ids(self, ids: list[int], limit: int) -> list[ChatHit]:
        """These stretches as search hits, in the given order."""
        ids = ids[: max(1, min(limit, 50))]
        if not ids:
            return []
        position = {chunk_id: i for i, chunk_id in enumerate(ids)}
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, substr(m.body, 1, 240) AS snip FROM chat_chunks m"
            f" WHERE m.id IN ({','.join('?' * len(ids))})",
            ids,
        )
        rows.sort(key=lambda row: position[row["id"]])
        return [_hit(row) for row in rows]

    def passage(self, chunk_id: int) -> ChatPassage | None:
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip FROM chat_chunks m WHERE m.id = ?", (chunk_id,)
        )
        if not rows:
            return None
        hit = _hit(rows[0])
        first, last = rows[0]["first_seq"], rows[0]["last_seq"]
        messages = [
            StoredMessage(
                seq=row["seq"],
                date=from_ms(row["date"]) or datetime.fromtimestamp(0, UTC),
                sender=row["sender"],
                from_me=bool(row["is_from_me"]),
                kind=row["kind"],
                text=row["body"],
            )
            for row in self._read(
                "SELECT seq, date, sender, is_from_me, kind, body FROM chat_messages"
                " WHERE chat_id = ? AND seq BETWEEN ? AND ? ORDER BY seq",
                (hit.chat_id, first, last),
            )
        ]
        earlier = self._read(
            "SELECT id, start_date FROM chat_chunks WHERE chat_id = ? AND first_seq < ?"
            " ORDER BY first_seq DESC LIMIT 1",
            (hit.chat_id, first),
        )
        later = self._read(
            "SELECT id, start_date FROM chat_chunks WHERE chat_id = ? AND first_seq > ?"
            " ORDER BY first_seq LIMIT 1",
            (hit.chat_id, first),
        )
        return ChatPassage(
            hit=hit,
            messages=messages,
            earlier=_neighbor(earlier),
            later=_neighbor(later),
        )

    def count(
        self, query: ChatQuery, *, group_by: ChatGroupBy = "none", tz: tzinfo = UTC
    ) -> ChatCount:
        where, params = _message_filters(query)
        rows = self._read(
            "SELECT x.date, x.sender, x.chat_id FROM chat_messages x"
            f" {where_sql(where)} ORDER BY x.date",
            params,
        )
        if not rows:
            return ChatCount(total=0, first=None, last=None)
        groups: list[tuple[str, int]] = []
        truncated = False
        if group_by in ("sender", "chat"):
            names = self.chat_names()
            counter: Counter[str] = Counter(
                (row["sender"] or "(system)")
                if group_by == "sender"
                else names.get(row["chat_id"], row["chat_id"])
                for row in rows
            )
            groups = counter.most_common()
            if len(groups) > MAX_GROUPS:
                groups, truncated = groups[:MAX_GROUPS], True
        elif group_by != "none":
            counter = Counter(period(from_ms(row["date"]), group_by, tz) for row in rows)  # type: ignore[arg-type]
            groups = sorted(counter.items())
            if len(groups) > MAX_GROUPS:
                groups, truncated = groups[-MAX_GROUPS:], True
        return ChatCount(
            total=len(rows),
            first=from_ms(rows[0]["date"]),
            last=from_ms(rows[-1]["date"]),
            groups=groups,
            groups_truncated=truncated,
        )

    def _count(self, source: str, params: list[Any]) -> int:
        return int(self._read(f"SELECT COUNT(*) AS n {source}", params)[0]["n"])


# ----- helpers -----


def chat_head(title: str, note: str) -> str:
    """The chat's name, with the owner's note when there is one: "Book Club (monthly
    novels)". Without a note it is the name alone, as before notes existed, so the vectors
    of chats without a note stay valid."""
    title, note = " ".join(title.split()), " ".join(note.split())
    if title and note:
        return f"{title} ({note})"
    return title or note


def chunk_spans(rows: Sequence[tuple[int, str, int]]) -> list[tuple[int, int]]:
    """Split (date ms, kind, text length) rows into stretches of conversation: a new one
    after a pause longer than CHUNK_GAP, or when one grows past its size limits."""
    spans: list[tuple[int, int]] = []
    start = 0
    chars = 0
    gap_ms = int(CHUNK_GAP.total_seconds() * 1000)
    for i, (date_ms, _kind, length) in enumerate(rows):
        if i > start and (
            date_ms - rows[i - 1][0] > gap_ms
            or i - start >= CHUNK_MAX_MESSAGES
            or chars + length > CHUNK_MAX_CHARS
        ):
            spans.append((start, i - 1))
            start, chars = i, 0
        chars += length
    if rows:
        spans.append((start, len(rows) - 1))
    return spans


def _chat_filter(chat: str) -> tuple[str, list[Any]]:
    needle = f"%{escape_like(fold(chat.strip()))}%"
    return (
        "(m.chat_id = ? OR m.chat_id IN"
        " (SELECT id FROM chats WHERE sift_fold(title) LIKE ? ESCAPE '\\'))",
        [chat.strip(), needle],
    )


def _marks(values: tuple[str, ...]) -> str:
    """Placeholders for an IN list; NULL (matches nothing) when the list is empty."""
    return ", ".join("?" * len(values)) or "NULL"


def _chunk_filters(query: ChatQuery) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if query.chat and query.chat.strip():
        sql, values = _chat_filter(query.chat)
        where.append(sql)
        params += values
    if query.app:
        where.append("m.chat_id IN (SELECT id FROM chats WHERE app = ?)")
        params.append(query.app)
    if query.apps is not None:
        where.append(f"m.chat_id IN (SELECT id FROM chats WHERE app IN ({_marks(query.apps)}))")
        params.extend(query.apps)
    if query.sender and query.sender.strip():
        where.append("sift_fold(m.senders) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(fold(query.sender.strip()))}%")
    if query.after is not None:
        where.append("m.end_date >= ?")
        params.append(to_ms(query.after))
    if query.before is not None:
        where.append("m.start_date < ?")
        params.append(to_ms(query.before))
    return where, params


def _message_filters(query: ChatQuery) -> tuple[list[str], list[Any]]:
    where = ["x.kind != 'system'"]
    params: list[Any] = []
    if query.chat and query.chat.strip():
        sql, values = _chat_filter(query.chat)
        where.append(sql.replace("m.chat_id", "x.chat_id"))
        params += values
    if query.app:
        where.append("x.chat_id IN (SELECT id FROM chats WHERE app = ?)")
        params.append(query.app)
    if query.apps is not None:
        where.append(f"x.chat_id IN (SELECT id FROM chats WHERE app IN ({_marks(query.apps)}))")
        params.extend(query.apps)
    if query.sender and query.sender.strip():
        where.append("sift_fold(x.sender) LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(fold(query.sender.strip()))}%")
    if query.after is not None:
        where.append("x.date >= ?")
        params.append(to_ms(query.after))
    if query.before is not None:
        where.append("x.date < ?")
        params.append(to_ms(query.before))
    if query.from_me is not None:
        where.append("x.is_from_me = ?")
        params.append(int(query.from_me))
    for word in (query.text or "").split():
        word = word.strip('"')
        if word:  # every word, anywhere in the message (Chinese and Japanese need no spaces)
            where.append("instr(sift_fold(x.body), ?) > 0")
            params.append(fold(word))
    return where, params


def _hit(row: sqlite3.Row) -> ChatHit:
    senders = row["senders"]
    return ChatHit(
        id=row["id"],
        chat_id=row["chat_id"],
        app=row["app"] or "",
        title=row["title"],
        start=from_ms(row["start_date"]) or datetime.fromtimestamp(0, UTC),
        end=from_ms(row["end_date"]) or datetime.fromtimestamp(0, UTC),
        senders=senders.split(", ") if senders else [],
        snippet=" ".join((row["snip"] or "").split()),
        messages=row["last_seq"] - row["first_seq"] + 1,
    )


def _neighbor(rows: list[sqlite3.Row]) -> tuple[int, datetime] | None:
    if not rows:
        return None
    return rows[0]["id"], from_ms(rows[0]["start_date"]) or datetime.fromtimestamp(0, UTC)


def _now_ms() -> int:
    return int(time.time() * 1000)
