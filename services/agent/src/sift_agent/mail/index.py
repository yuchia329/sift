"""SQLite + FTS5 index of every connected mailbox: the "Index" and "Find" of SIFT.

One writer (the sync job, `python -m sift_agent sync`) and read-only readers (the agent's
tools in the web service). WAL mode lets them run at the same time.

Counting questions ("how many emails did I get from X, and when?") are answered with exact
SQL over this index, never estimated by the model. The same email in two accounts (for
example iCloud forwarding to Gmail) is counted once, by its RFC 5322 Message-ID.

Chinese and Japanese are written without spaces, so the word tokenizer sees a whole run of
characters as one token and "東京" would not match "會議在東京". Such runs are indexed a
second time, in mail_cjk, as overlapping character pairs ("會議 議在 在東 東京 京"), and a
query word like "東京駅" becomes the phrase "東京 京駅".
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Literal

from .classify import CATEGORIES
from .model import Address, MailItem
from .sanitize import (
    CJK_CHARS,
    is_forward_subject,
    normalize_width,
    sanitize_line,
    sanitize_text,
)

logger = logging.getLogger(__name__)

BODY_MAX_CHARS = 20_000
PROMOTION_BODY_MAX_CHARS = 2_000  # promotions: enough to find a code or a product name
# A promotion's relevance is scaled by this (bm25 is negative: closer to 0 ranks lower).
PROMOTION_RANK_FACTOR = 0.5
SNIPPET_TOKENS = 18
MAX_GROUPS = 120
HIGHLIGHT = ("«", "»")
WAL_SIZE_LIMIT = 64 * 1024 * 1024  # bytes the WAL file is truncated to after a checkpoint
# Stored dates are clamped to this range: a forged Date header must not break reading.
MIN_DATE_MS = 0  # 1970-01-01 UTC
MAX_DATE_MS = 4_102_444_800_000  # 2100-01-01 UTC

Sort = Literal["relevance", "newest", "oldest"]
GroupBy = Literal["none", "year", "month", "week", "day", "sender", "category"]

_SCHEMA_V1 = """
CREATE TABLE mail_accounts (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    display_name TEXT NOT NULL,
    address TEXT,
    state TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    last_sync_at INTEGER,
    last_success_at INTEGER,
    last_error TEXT
);
CREATE TABLE mail_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES mail_accounts(id) ON DELETE CASCADE,
    provider_id TEXT NOT NULL,
    thread_id TEXT,
    message_id TEXT,
    date INTEGER NOT NULL,
    from_name TEXT NOT NULL DEFAULT '',
    from_addr TEXT NOT NULL DEFAULT '',
    from_text TEXT NOT NULL DEFAULT '',
    to_json TEXT NOT NULL DEFAULT '[]',
    cc_json TEXT NOT NULL DEFAULT '[]',
    recipients_text TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    folder TEXT,
    labels TEXT NOT NULL DEFAULT '[]',
    attachment_names TEXT NOT NULL DEFAULT '',
    has_attachments INTEGER NOT NULL DEFAULT 0,
    is_from_me INTEGER NOT NULL DEFAULT 0,
    unread INTEGER,
    indexed_at INTEGER NOT NULL,
    UNIQUE (account_id, provider_id)
);
CREATE INDEX mail_by_date ON mail_messages(date);
CREATE INDEX mail_by_from ON mail_messages(from_addr, date);
CREATE INDEX mail_by_thread ON mail_messages(account_id, thread_id);
CREATE INDEX mail_by_message_id ON mail_messages(message_id);
CREATE VIRTUAL TABLE mail_fts USING fts5(
    subject, from_text, recipients_text, body, attachment_names,
    content='mail_messages', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
CREATE TRIGGER mail_fts_insert AFTER INSERT ON mail_messages BEGIN
    INSERT INTO mail_fts(rowid, subject, from_text, recipients_text, body, attachment_names)
    VALUES (new.id, new.subject, new.from_text, new.recipients_text, new.body,
            new.attachment_names);
END;
CREATE TRIGGER mail_fts_delete AFTER DELETE ON mail_messages BEGIN
    INSERT INTO mail_fts(mail_fts, rowid, subject, from_text, recipients_text, body,
                         attachment_names)
    VALUES ('delete', old.id, old.subject, old.from_text, old.recipients_text, old.body,
            old.attachment_names);
END;
CREATE TRIGGER mail_fts_update AFTER UPDATE ON mail_messages BEGIN
    INSERT INTO mail_fts(mail_fts, rowid, subject, from_text, recipients_text, body,
                         attachment_names)
    VALUES ('delete', old.id, old.subject, old.from_text, old.recipients_text, old.body,
            old.attachment_names);
    INSERT INTO mail_fts(rowid, subject, from_text, recipients_text, body, attachment_names)
    VALUES (new.id, new.subject, new.from_text, new.recipients_text, new.body,
            new.attachment_names);
END;
"""

_SCHEMA_V2 = """
CREATE VIRTUAL TABLE mail_cjk USING fts5(text, tokenize='unicode61 remove_diacritics 0');
CREATE TRIGGER mail_cjk_delete AFTER DELETE ON mail_messages BEGIN
    DELETE FROM mail_cjk WHERE rowid = old.id;
END;
-- Emails indexed before mail_cjk existed (the same text as _index_cjk), one row at a time
INSERT INTO mail_cjk (rowid, text)
SELECT id, pairs FROM (
    SELECT id, sift_cjk_pairs(
        coalesce(subject, '') || ' ' || coalesce(from_text, '') || ' '
        || coalesce(recipients_text, '') || ' ' || coalesce(body, '') || ' '
        || coalesce(attachment_names, '')
    ) AS pairs
    FROM mail_messages
) WHERE pairs != '';
"""

# Gmail-style categories (mail/classify.py). NULL: indexed before categories, or not known.
_SCHEMA_V3 = """
ALTER TABLE mail_messages ADD COLUMN category TEXT;
CREATE INDEX mail_by_category ON mail_messages(category, date);
"""

_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3)

# Column weights for bm25(): subject, from, recipients, body, attachment names.
_BM25 = "bm25(mail_fts, 8.0, 4.0, 2.0, 1.0, 3.0)"

_UPSERT = """
INSERT INTO mail_messages (
    account_id, provider_id, thread_id, message_id, date, from_name, from_addr, from_text,
    to_json, cc_json, recipients_text, subject, body, folder, labels, attachment_names,
    has_attachments, is_from_me, unread, category, indexed_at
) VALUES (
    :account_id, :provider_id, :thread_id, :message_id, :date, :from_name, :from_addr,
    :from_text, :to_json, :cc_json, :recipients_text, :subject, :body, :folder, :labels,
    :attachment_names, :has_attachments, :is_from_me, :unread, :category, :indexed_at
)
ON CONFLICT (account_id, provider_id) DO UPDATE SET
    thread_id = excluded.thread_id, message_id = excluded.message_id, date = excluded.date,
    from_name = excluded.from_name, from_addr = excluded.from_addr,
    from_text = excluded.from_text, to_json = excluded.to_json, cc_json = excluded.cc_json,
    recipients_text = excluded.recipients_text, subject = excluded.subject,
    body = excluded.body, folder = excluded.folder, labels = excluded.labels,
    attachment_names = excluded.attachment_names, has_attachments = excluded.has_attachments,
    is_from_me = excluded.is_from_me, unread = excluded.unread,
    category = coalesce(excluded.category, mail_messages.category),
    indexed_at = excluded.indexed_at
"""

_HIT_COLUMNS = (
    "m.id, m.account_id, m.provider_id, m.date, m.from_name, m.from_addr, m.to_json, m.cc_json,"
    " m.subject,"
    " m.folder, m.labels, m.attachment_names, m.thread_id, m.is_from_me, m.category,"
    " coalesce(m.message_id, 'id:' || m.id) AS dedupe_key"
)

# Words that carry no meaning in a mail search. Dropped from multi-word queries so an
# implicit AND does not fail on them; quoted phrases are left alone.
_STOPWORDS = frozenset(
    "a about all an and any are as at be by email emails for from have i in is it mail me"
    " message messages my of on or our some something sometime that the this to was we"
    " were with you your".split()
)
_QUERY_TOKEN = re.compile(r'"([^"]*)"|(\S+)')
_WORD = re.compile(r"\w+", re.UNICODE)
_CJK_RUN = re.compile(f"[{CJK_CHARS}]+")  # Chinese or Japanese text: see mail_cjk
_BRACKETED_ADDRESS = re.compile(r"[<‹]\s*([^\s<>‹›]+@[^\s<>‹›]+)\s*[>›]")
# RFC 5322 atext without '/', and a dotted domain: what an address is allowed to look like
# in the index. Anything else (a URL with an @ in it, quoted junk) is dropped.
_PLAIN_ADDRESS = re.compile(r"[\w.!#$%&'*+=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+")


# ----- query and result types -----


@dataclass(frozen=True, slots=True)
class MailQuery:
    text: str | None = None
    sender: str | None = None  # name, address or domain (substring), or an exact address
    recipient: str | None = None
    after: datetime | None = None  # inclusive
    before: datetime | None = None  # exclusive
    account: str | None = None
    accounts: tuple[str, ...] | None = None  # only these mailboxes (the message's scope)
    has_attachment: bool | None = None
    from_me: bool | None = None
    category: str | None = None  # only this category (mail/classify.py)
    exclude_promotions: bool = False


@dataclass(frozen=True, slots=True)
class MailHit:
    id: int
    account_id: str
    date: datetime
    sender: Address
    to: list[Address]
    cc: list[Address]
    subject: str
    snippet: str
    folder: str | None
    labels: list[str]
    attachment_names: list[str]
    thread_id: str | None
    from_me: bool
    provider_id: str = ""
    category: str | None = None  # the provider's id: stable across re-indexing (eval cases use it)

    @property
    def key(self) -> str:
        """`account:provider_id`, a stable reference to one email."""
        return f"{self.account_id}:{self.provider_id}"


@dataclass(frozen=True, slots=True)
class AttachmentCandidate:
    provider_id: str
    date: datetime
    sender: str
    subject: str


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: list[MailHit]
    total: int
    relaxed: bool = False  # every word could not match together; any word matched instead
    match: str | None = None


@dataclass(frozen=True, slots=True)
class CountResult:
    total: int
    first: datetime | None
    last: datetime | None
    groups: list[tuple[str, int]] = field(default_factory=list)
    groups_truncated: bool = False
    senders: list[tuple[Address, int]] = field(default_factory=list)  # group_by=sender


@dataclass(frozen=True, slots=True)
class Person:
    name: str
    email: str
    received: int  # emails from them
    sent: int  # emails the owner sent to them
    first: datetime | None
    last: datetime | None


@dataclass(frozen=True, slots=True)
class StoredMail:
    hit: MailHit
    body: str
    message_id: str | None
    unread: bool | None


@dataclass(frozen=True, slots=True)
class AccountOverview:
    id: str
    provider: str
    display_name: str
    address: str | None
    messages: int
    oldest: datetime | None
    newest: datetime | None
    last_sync_at: datetime | None
    last_success_at: datetime | None
    last_error: str | None


# ----- the index -----


class MailIndex:
    """Thread-safe wrapper around one SQLite connection."""

    def __init__(self, conn: sqlite3.Connection, *, readonly: bool) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self.readonly = readonly

    @classmethod
    def open(cls, path: Path) -> MailIndex:
        """Open for writing (the sync job). Creates and migrates the database.

        On the server the index directory is shared with the web service's group (it has the
        setgid bit): the database is then made group-read-write, a mode SQLite copies to its
        -wal and -shm files, so the read-only web service can use them.
        """
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        share_with_group(path)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT}")
        add_functions(conn)
        try:
            migrate(conn)
        except BaseException:
            conn.close()
            raise
        return cls(conn, readonly=False)

    @classmethod
    def open_readonly(cls, path: Path) -> MailIndex | None:
        """Open for the agent's tools.

        None if no sync has created the index yet, or if it cannot be read (damaged, or
        wrong permissions): the web service then runs without mail tools instead of failing.
        """
        try:
            if not path.exists():
                return None
        except OSError as exc:
            logger.warning("mail index not accessible", exc_info=exc)
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False
            )
            conn.execute("PRAGMA busy_timeout=10000")
            add_functions(conn)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < len(_MIGRATIONS):  # empty, or not migrated yet: no sync has run
                conn.close()
                return None
            conn.execute("SELECT 1 FROM mail_accounts LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            logger.warning("mail index unreadable", exc_info=exc)
            return None
        return cls(conn, readonly=True)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        if self.readonly:
            raise RuntimeError("the mail index is open read-only")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _read(self, sql: str, params: Iterable[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cursor = self._conn.execute(sql, params)  # type: ignore[arg-type]
            cursor.row_factory = sqlite3.Row
            return cursor.fetchall()

    # ----- accounts and sync state -----

    def ensure_account(self, account_id: str, provider: str, display_name: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO mail_accounts (id, provider, display_name, created_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                " provider = excluded.provider, display_name = excluded.display_name",
                (account_id, provider, display_name, _now_ms()),
            )

    def get_state(self, account_id: str) -> dict[str, Any]:
        rows = self._read("SELECT state FROM mail_accounts WHERE id = ?", (account_id,))
        return json.loads(rows[0]["state"]) if rows else {}

    def set_state(self, account_id: str, state: dict[str, Any]) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE mail_accounts SET state = ? WHERE id = ?",
                (json.dumps(state, separators=(",", ":")), account_id),
            )

    def set_address(self, account_id: str, address: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE mail_accounts SET address = ? WHERE id = ?",
                (address.strip().lower(), account_id),
            )

    def record_sync(self, account_id: str, *, error: str | None) -> None:
        now = _now_ms()
        with self._write() as conn:
            if error is None:
                conn.execute(
                    "UPDATE mail_accounts SET last_sync_at = ?, last_success_at = ?,"
                    " last_error = NULL WHERE id = ?",
                    (now, now, account_id),
                )
            else:
                conn.execute(
                    "UPDATE mail_accounts SET last_sync_at = ?, last_error = ? WHERE id = ?",
                    (now, error[:500], account_id),
                )

    def remove_account(self, account_id: str) -> int:
        with self._write() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM mail_messages WHERE account_id = ?", (account_id,)
            ).fetchone()[0]
            conn.execute("DELETE FROM mail_accounts WHERE id = ?", (account_id,))
        return int(count)

    def account_names(self) -> dict[str, str]:
        """Account id -> display name. Cheap: used on every turn."""
        rows = self._read("SELECT id, display_name FROM mail_accounts ORDER BY created_at")
        return {row["id"]: row["display_name"] for row in rows}

    def overview(self) -> list[AccountOverview]:
        rows = self._read(
            "SELECT a.*, (SELECT COUNT(*) FROM mail_messages m WHERE m.account_id = a.id) AS n,"
            " (SELECT MIN(date) FROM mail_messages m WHERE m.account_id = a.id) AS oldest,"
            " (SELECT MAX(date) FROM mail_messages m WHERE m.account_id = a.id) AS newest"
            " FROM mail_accounts a ORDER BY a.created_at"
        )
        return [
            AccountOverview(
                id=row["id"],
                provider=row["provider"],
                display_name=row["display_name"],
                address=row["address"],
                messages=row["n"],
                oldest=from_ms(row["oldest"]),
                newest=from_ms(row["newest"]),
                last_sync_at=from_ms(row["last_sync_at"]),
                last_success_at=from_ms(row["last_success_at"]),
                last_error=row["last_error"],
            )
            for row in rows
        ]

    # ----- writing messages -----

    def upsert(
        self, account_id: str, items: Iterable[MailItem], *, body_max_chars: int = BODY_MAX_CHARS
    ) -> int:
        """Insert or replace emails. Bodies and subjects are sanitized here, for every source."""
        if not self._read("SELECT 1 FROM mail_accounts WHERE id = ?", (account_id,)):
            raise KeyError(f"unknown mail account {account_id!r}")
        now = _now_ms()
        rows = [_row(account_id, item, now, body_max_chars) for item in items]
        if rows:
            with self._write() as conn:
                for row in rows:
                    rowid = conn.execute(_UPSERT + " RETURNING id", row).fetchone()[0]
                    _index_cjk(conn, rowid, row)
        return len(rows)

    def set_categories(self, account_id: str, categories: dict[str, str]) -> int:
        """Set the category of emails already indexed ({provider_id: category})."""
        rows = [
            (category, account_id, provider_id)
            for provider_id, category in categories.items()
            if category in CATEGORIES
        ]
        if not rows:
            return 0
        with self._write() as conn:
            cursor = conn.executemany(
                "UPDATE mail_messages SET category = ? WHERE account_id = ? AND provider_id = ?",
                rows,
            )
            return max(cursor.rowcount, 0)

    def delete(self, account_id: str, provider_ids: Iterable[str]) -> int:
        ids = [(account_id, provider_id) for provider_id in provider_ids]
        if not ids:
            return 0
        with self._write() as conn:
            cursor = conn.executemany(
                "DELETE FROM mail_messages WHERE account_id = ? AND provider_id = ?", ids
            )
            return max(cursor.rowcount, 0)  # excludes the FTS trigger's own changes

    def attachment_candidates(self, account_id: str) -> list[AttachmentCandidate]:
        """Emails with attachments that are not promotions or social, newest first."""
        rows = self._read(
            "SELECT provider_id, date, from_name, from_addr, subject FROM mail_messages"
            " WHERE account_id = ? AND has_attachments = 1"
            " AND (category IS NULL OR category NOT IN ('promotions', 'social'))"
            " ORDER BY date DESC",
            (account_id,),
        )
        return [
            AttachmentCandidate(
                provider_id=row["provider_id"],
                date=from_ms(row["date"]) or datetime.fromtimestamp(0, UTC),
                sender=Address(row["from_name"], row["from_addr"]).display(),
                subject=row["subject"],
            )
            for row in rows
        ]

    def provider_ids(self, account_id: str, prefix: str = "") -> set[str]:
        rows = self._read(
            "SELECT provider_id FROM mail_messages WHERE account_id = ?"
            " AND substr(provider_id, 1, ?) = ?",
            (account_id, len(prefix), prefix),
        )
        return {row["provider_id"] for row in rows}

    # ----- for search by meaning (semantic/) -----

    def message_count(self) -> int:
        return self._read("SELECT count(*) FROM mail_messages")[0][0]

    def embedding_stamps(self) -> list[tuple[int, int, bool, int]]:
        """(id, indexed_at, is a promotion, date ms) of every email: cheap, read every run."""
        rows = self._read(
            "SELECT id, indexed_at, coalesce(category = 'promotions', 0), date FROM mail_messages"
        )
        return [(r[0], r[1], bool(r[2]), r[3]) for r in rows]

    def embedding_texts(self, ids: list[int]) -> dict[int, tuple[str, str, str, bool]]:
        """{id: (subject, sender name or address, body, is a promotion)}."""
        out: dict[int, tuple[str, str, str, bool]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = self._read(
                "SELECT id, subject, coalesce(nullif(from_name, ''), from_addr), body,"
                " coalesce(category = 'promotions', 0) FROM mail_messages"
                f" WHERE id IN ({','.join('?' * len(chunk))})",
                chunk,
            )
            out.update({r[0]: (r[1], r[2] or "", r[3], bool(r[4])) for r in rows})
        return out

    def ids_matching(self, query: MailQuery) -> list[int] | None:
        """Ids of the emails the filters (and keywords, if any) allow. None when the query
        has no filter and no keywords: every email."""
        where, params = _filters(query)
        source = "FROM mail_messages m"
        if query.text:
            plan = TextPlan.build(query.text)
            if plan is None:
                return []
            source, where, params = plan.source, [*plan.where, *where], [*plan.params, *params]
        elif not where:
            return None
        return [row[0] for row in self._read(f"SELECT m.id {source} {where_sql(where)}", params)]

    def hits_by_ids(self, ids: list[int], limit: int) -> list[MailHit]:
        """These emails as search hits, in the given order (copies in two mailboxes once)."""
        if not ids:
            return []
        position = {mail_id: i for i, mail_id in enumerate(ids)}
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, substr(m.body, 1, 240) AS snip FROM mail_messages m"
            f" WHERE m.id IN ({','.join('?' * len(ids))})",
            ids,
        )
        rows.sort(key=lambda row: position[row["id"]])
        return _dedupe(rows, limit)

    def optimize(self) -> None:
        with self._write() as conn:
            conn.execute("INSERT INTO mail_fts(mail_fts) VALUES ('optimize')")

    def checkpoint_wal(self) -> None:
        """Copy the WAL into the database and shrink the WAL file (end of a sync run)."""
        if self.readonly:
            raise RuntimeError("the mail index is open read-only")
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    # ----- reading -----

    def search(
        self, query: MailQuery, *, sort: Sort = "relevance", limit: int = 10
    ) -> SearchResult:
        limit = max(1, min(limit, 50))
        where, params = _filters(query)
        if not query.text:
            order = "m.date ASC" if sort == "oldest" else "m.date DESC"
            rows = self._read(
                f"SELECT {_HIT_COLUMNS}, substr(m.body, 1, 240) AS snip FROM mail_messages m"
                f" {where_sql(where)} ORDER BY {order} LIMIT ?",
                [*params, limit * 3],
            )
            total = self._count_distinct("FROM mail_messages m", where, params)
            return SearchResult(hits=_dedupe(rows, limit), total=total)

        plan = TextPlan.build(query.text)
        if plan is None:
            return SearchResult(hits=[], total=0)  # only symbols: nothing can match
        relaxed = False
        total = self._count_distinct(plan.source, [*plan.where, *where], [*plan.params, *params])
        if total == 0:
            loose = TextPlan.build(query.text, any_word=True)
            if loose is not None and loose != plan:
                loose_total = self._count_distinct(
                    loose.source, [*loose.where, *where], [*loose.params, *params]
                )
                if loose_total:
                    plan, total, relaxed = loose, loose_total, True
        if total == 0:
            return SearchResult(hits=[], total=0, match=plan.match)
        rank = plan.rank
        if rank.startswith("bm25("):  # promotions rank lower, but still rank
            rank = (
                f"{rank} * (CASE WHEN m.category = 'promotions'"
                f" THEN {PROMOTION_RANK_FACTOR} ELSE 1.0 END)"
            )
        order = {"newest": "m.date DESC", "oldest": "m.date ASC"}.get(sort, f"{rank}, m.date DESC")
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, {plan.snippet} AS snip {plan.source}"
            f" {where_sql([*plan.where, *where])} ORDER BY {order} LIMIT ?",
            [*plan.params, *params, limit * 3],
        )
        hits = _dedupe(rows, limit)
        if plan.snippet == "m.body":  # no word index to cut a snippet with: cut it here
            hits = [replace(h, snippet=cjk_snippet(h.snippet, plan.cjk_words)) for h in hits]
        return SearchResult(hits=hits, total=total, relaxed=relaxed, match=plan.match)

    def count(
        self, query: MailQuery, *, group_by: GroupBy = "none", tz: tzinfo = UTC
    ) -> CountResult:
        where, params = _filters(query)
        source = "FROM mail_messages m"
        if query.text:
            plan = TextPlan.build(query.text)
            if plan is None:
                return CountResult(total=0, first=None, last=None)  # only symbols: no match
            source, where, params = plan.source, [*plan.where, *where], [*plan.params, *params]
        rows = self._read(
            "SELECT m.date, m.from_addr, m.from_name, m.category,"
            " coalesce(m.message_id, 'id:' || m.id) AS k"
            f" {source} {where_sql(where)} ORDER BY m.date",
            params,
        )
        seen: set[str] = set()
        unique = []
        for row in rows:
            if row["k"] not in seen:
                seen.add(row["k"])
                unique.append(row)
        if not unique:
            return CountResult(total=0, first=None, last=None)
        first, last = from_ms(unique[0]["date"]), from_ms(unique[-1]["date"])
        groups: list[tuple[str, int]] = []
        senders: list[tuple[Address, int]] = []
        truncated = False
        if group_by == "sender":
            names: dict[str, str] = {}
            counter: Counter[str] = Counter()
            for row in unique:
                key = row["from_addr"] or row["from_name"] or "(unknown sender)"
                counter[key] += 1
                if row["from_name"]:
                    names[key] = row["from_name"]
            for key, n in counter.most_common():
                if "@" in key:
                    sender = Address(name=names.get(key, ""), email=key)
                else:
                    sender = Address(name=key, email="")
                senders.append((sender, n))
                groups.append((sender.display(), n))
            if len(groups) > MAX_GROUPS:  # the senders with the most emails are kept
                groups, senders, truncated = groups[:MAX_GROUPS], senders[:MAX_GROUPS], True
        elif group_by == "category":
            counter = Counter(row["category"] or "uncategorized" for row in unique)
            groups = counter.most_common()
        elif group_by != "none":
            counter = Counter(period(from_ms(row["date"]), group_by, tz) for row in unique)  # type: ignore[arg-type]
            groups = sorted(counter.items())
            if len(groups) > MAX_GROUPS:  # the most recent periods are kept
                groups, truncated = groups[-MAX_GROUPS:], True
        return CountResult(
            total=len(unique),
            first=first,
            last=last,
            groups=groups,
            groups_truncated=truncated,
            senders=senders,
        )

    def people(
        self, text: str, *, limit: int = 10, accounts: tuple[str, ...] | None = None
    ) -> list[Person]:
        """Senders whose name or address contains `text`; with `accounts`, only from those
        mailboxes (and the emails the user sent them counted there too)."""
        addr_needle = f"%{escape_like(text.strip().lower())}%"
        name_needle = f"%{escape_like(fold(text.strip()))}%"
        within, sent_within, within_params = "", "", []
        if accounts is not None:
            marks = ", ".join("?" * len(accounts)) or "NULL"
            within = f" AND account_id IN ({marks})"
            sent_within = f" AND m.account_id IN ({marks})"
            within_params = list(accounts)
        rows = self._read(
            "SELECT from_addr, COUNT(DISTINCT coalesce(message_id, 'id:' || id)) AS n,"
            " MIN(date) AS first, MAX(date) AS last FROM mail_messages"
            " WHERE from_addr != '' AND is_from_me = 0"
            " AND (from_addr LIKE ? ESCAPE '\\' OR sift_fold(from_name) LIKE ? ESCAPE '\\')"
            f"{within} GROUP BY from_addr ORDER BY n DESC, last DESC LIMIT ?",
            (addr_needle, name_needle, *within_params, max(1, min(limit, 25))),
        )
        people: list[Person] = []
        for row in rows:
            addr = row["from_addr"]
            name_rows = self._read(
                "SELECT from_name FROM mail_messages WHERE from_addr = ? AND from_name != ''"
                f"{within} ORDER BY date DESC LIMIT 1",
                (addr, *within_params),
            )
            sent_rows = self._read(
                "SELECT COUNT(DISTINCT coalesce(m.message_id, 'id:' || m.id)) AS n"
                f" FROM mail_messages m WHERE m.is_from_me = 1{sent_within}"
                " AND EXISTS ("
                " SELECT 1 FROM json_each(m.to_json) j WHERE json_extract(j.value, '$.email') = ?"
                " UNION ALL"
                " SELECT 1 FROM json_each(m.cc_json) j WHERE json_extract(j.value, '$.email') = ?)",
                (*within_params, addr, addr),
            )
            people.append(
                Person(
                    name=name_rows[0]["from_name"] if name_rows else "",
                    email=addr,
                    received=row["n"],
                    sent=sent_rows[0]["n"] if sent_rows else 0,
                    first=from_ms(row["first"]),
                    last=from_ms(row["last"]),
                )
            )
        return people

    def get(self, mail_id: int) -> StoredMail | None:
        return self._stored("m.id = ?", (mail_id,))

    def get_by_key(self, account_id: str, provider_id: str) -> StoredMail | None:
        """By mailbox and provider id, which survive a rebuild of the index (ids do not)."""
        return self._stored("m.account_id = ? AND m.provider_id = ?", (account_id, provider_id))

    def _stored(self, where: str, params: tuple[Any, ...]) -> StoredMail | None:
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip, m.body, m.message_id, m.unread"
            f" FROM mail_messages m WHERE {where}",
            params,
        )
        if not rows:
            return None
        row = rows[0]
        unread = row["unread"]
        return StoredMail(
            hit=_hit(row),
            body=row["body"],
            message_id=row["message_id"],
            unread=None if unread is None else bool(unread),
        )

    def thread(self, account_id: str, thread_id: str, *, limit: int = 25) -> list[MailHit]:
        rows = self._read(
            f"SELECT {_HIT_COLUMNS}, '' AS snip FROM mail_messages m"
            " WHERE m.account_id = ? AND m.thread_id = ? ORDER BY m.date LIMIT ?",
            (account_id, thread_id, limit),
        )
        return [_hit(row) for row in rows]

    def _count_distinct(self, source: str, where: list[str], params: list[Any]) -> int:
        rows = self._read(
            f"SELECT COUNT(DISTINCT coalesce(m.message_id, 'id:' || m.id)) AS n"
            f" {source} {where_sql(where)}",
            params,
        )
        return int(rows[0]["n"])


# ----- FTS query building -----


def build_match(text: str | None, *, any_word: bool = False) -> str | None:
    """A safe FTS5 expression from free text written by the model.

    Words are quoted (so FTS syntax characters cannot break the query) and matched as
    prefixes; "quoted phrases" stay phrases; OR between words is kept; NOT word or -word
    excludes emails with that word. Everything else is an implicit AND, or OR when any_word
    is set. None when nothing searchable is left (only symbols, or only excluded words).
    Chinese and Japanese words are left to `build_cjk_match`.
    """
    return _latin_query(text, any_word=any_word).match


@dataclass(frozen=True, slots=True)
class _LatinQuery:
    match: str | None  # the words to find, with the exclusions applied
    exclude: str | None  # the excluded words alone, for a query whose other words are CJK


def _latin_query(text: str | None, *, any_word: bool = False) -> _LatinQuery:
    if not text:
        return _LatinQuery(None, None)
    groups: list[str] = []
    pending_or = False
    terms: list[tuple[str, bool]] = []  # (term, is_phrase)
    excluded: list[tuple[str, bool]] = []
    negate_next = False
    has_cjk = False  # Chinese or Japanese words to find: English stopwords are then dropped
    for phrase, bare in _QUERY_TOKEN.findall(normalize_width(text)):
        negate, negate_next = negate_next, False
        if phrase:
            words = _latin_words(phrase)
            if words:
                (excluded if negate else terms).append((" ".join(words), True))
            has_cjk = has_cjk or (not negate and bool(_CJK_RUN.search(phrase)))
            continue
        if bare.upper() == "OR":
            terms.append(("OR", False))
            continue
        if bare.upper() == "AND":
            continue
        if bare.upper() == "NOT":
            negate_next = True
            continue
        if bare.startswith("-") and len(bare) > 1:
            negate, bare = True, bare[1:]
        words = _latin_words(bare)
        if negate:
            if words:  # "-amazon.com" excludes the phrase "amazon com", not every "com"
                excluded.append((" ".join(words), len(words) > 1))
            continue
        has_cjk = has_cjk or bool(_CJK_RUN.search(bare))
        for word in words:
            terms.append((word, False))
    meaningful = [t for t, phrase in terms if t != "OR" and (phrase or t.lower() not in _STOPWORDS)]
    keep_stopwords = not meaningful and not has_cjk
    for term, is_phrase in terms:
        if term == "OR":
            pending_or = bool(groups)
            continue
        if not is_phrase and not keep_stopwords and term.lower() in _STOPWORDS:
            continue
        quoted = _quote(term, is_phrase)
        if pending_or and groups:
            groups[-1] = f"{groups[-1]} OR {quoted}"
        else:
            groups.append(quoted)
        pending_or = False
    exclude = " OR ".join(_quote(term, is_phrase) for term, is_phrase in excluded) or None
    if not groups:
        return _LatinQuery(None, exclude)
    if any_word:
        expression = " OR ".join(g if " OR " not in g else f"({g})" for g in groups)
    else:
        expression = " AND ".join(f"({g})" if " OR " in g else g for g in groups)
    if exclude:
        expression = f"({expression}) NOT ({exclude})"
    return _LatinQuery(expression, exclude)


def _quote(term: str, is_phrase: bool) -> str:
    quoted = '"' + term.replace('"', "") + '"'
    return quoted + "*" if not is_phrase and len(term) >= 3 else quoted


def _latin_words(text: str) -> list[str]:
    """Words for the word index: CJK runs are left out ("iPhone手機" -> ["iPhone"])."""
    return [part for word in _WORD.findall(text) for part in _CJK_RUN.split(word) if part]


@dataclass(frozen=True, slots=True)
class CjkMatch:
    include: str | None  # FTS expression over mail_cjk, or None
    exclude: str | None
    words: tuple[str, ...]  # the runs looked for, for snippets


def build_cjk_match(text: str | None, *, any_word: bool = False) -> CjkMatch:
    """The Chinese and Japanese words of a query as phrases of character pairs.

    OR between two such words is kept ("租約 OR 租賃"). With any_word, a run is any of its
    pairs instead: "東京會議" then finds "會議在東京", ranked by how many of the pairs an
    email has.
    """
    groups: list[list[str]] = []  # AND between groups, OR inside one
    exclude: list[str] = []
    words: list[str] = []
    negate_next = pending_or = False
    for phrase, bare in _QUERY_TOKEN.findall(normalize_width(text or "")):
        negate, negate_next = negate_next, False
        token = phrase or bare
        if not phrase:
            keyword = bare.upper()
            if keyword == "OR":
                pending_or = bool(groups)
                continue
            if keyword == "NOT":
                negate_next = True
                continue
            if bare.startswith("-") and len(bare) > 1:
                negate, token = True, bare[1:]
        joins_or, pending_or = pending_or and not negate, False
        for run in _CJK_RUN.findall(token):
            if negate:
                exclude.append(_pair_phrase(run))
                continue
            if any_word and len(run) > 2:
                pairs = list(dict.fromkeys(run[i : i + 2] for i in range(len(run) - 1)))
                term = " OR ".join(f'"{pair}"' for pair in pairs)
                words.extend(pairs)
            else:
                term = _pair_phrase(run)
                words.append(run)
            if joins_or:
                groups[-1].append(term)
                joins_or = False
            else:
                groups.append([term])
    if any_word:
        include = " OR ".join(term for group in groups for term in group)
    else:
        include = " AND ".join(
            group[0] if len(group) == 1 else "(" + " OR ".join(group) + ")" for group in groups
        )
    return CjkMatch(
        include=include or None,
        exclude=" OR ".join(exclude) or None,
        words=tuple(words),
    )


def cjk_pairs(text: str) -> str:
    """'會議在東京' -> '會議 議在 在東 東京 京': what mail_cjk indexes. The last character of
    each run is added alone, so a one-character query finds it too."""
    out: list[str] = []
    for run in _CJK_RUN.findall(text):
        out.extend(run[i : i + 2] for i in range(len(run) - 1))
        out.append(run[-1])
    return " ".join(out)


def _pair_phrase(run: str) -> str:
    if len(run) == 1:
        return f'"{run}"*'  # pairs that start with it, or a run that ends with it
    return '"' + " ".join(run[i : i + 2] for i in range(len(run) - 1)) + '"'


def searchable(text: str | None) -> bool:
    """False when a query has nothing to search for (only symbols, or only excluded words)."""
    return bool(text) and TextPlan.build(text) is not None  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class FtsTables:
    """A table of rows (aliased `m`, its text in `m.body`) and its two word indexes: the
    FTS5 word index and the character-pair index for Chinese and Japanese."""

    rows: str
    fts: str
    cjk: str
    bm25: str  # the rank expression of the word index
    body_column: int  # the word index's column snippets are cut from
    date: str = "date"  # the rows' date column (newest first when no index can rank)


MAIL_TABLES = FtsTables("mail_messages", "mail_fts", "mail_cjk", _BM25, 3)


@dataclass(frozen=True, slots=True)
class TextPlan:
    """Where the words of a query are looked up: the word index, the CJK index, or both."""

    source: str
    where: tuple[str, ...]
    params: tuple[Any, ...]
    rank: str
    snippet: str
    match: str | None
    cjk_words: tuple[str, ...]

    @staticmethod
    def build(
        text: str, *, any_word: bool = False, tables: FtsTables = MAIL_TABLES
    ) -> TextPlan | None:
        t = tables
        latin = _latin_query(text, any_word=any_word)
        match = latin.match
        cjk = build_cjk_match(text, any_word=any_word)
        if not match and not cjk.include:
            return None
        where: list[str] = []
        params: list[Any] = []
        start, end = HIGHLIGHT
        if match and cjk.include and any_word:  # either kind of word may match
            source, rank, snippet = f"FROM {t.rows} m", f"m.{t.date} DESC", "m.body"
            where.append(
                f"(m.id IN (SELECT rowid FROM {t.fts} WHERE {t.fts} MATCH ?)"
                f" OR m.id IN (SELECT rowid FROM {t.cjk} WHERE {t.cjk} MATCH ?))"
            )
            params += [match, cjk.include]
            if latin.exclude:  # an email found by its CJK words may still have one
                where.append(f"m.id NOT IN (SELECT rowid FROM {t.fts} WHERE {t.fts} MATCH ?)")
                params.append(latin.exclude)
        elif match:
            source = f"FROM {t.fts} JOIN {t.rows} m ON m.id = {t.fts}.rowid"
            rank = t.bm25
            snippet = (
                f"snippet({t.fts}, {t.body_column}, '{start}', '{end}', ' … ', {SNIPPET_TOKENS})"
            )
            where.append(f"{t.fts} MATCH ?")
            params.append(match)
            if cjk.include:
                where.append(f"m.id IN (SELECT rowid FROM {t.cjk} WHERE {t.cjk} MATCH ?)")
                params.append(cjk.include)
        else:
            source = f"FROM {t.cjk} JOIN {t.rows} m ON m.id = {t.cjk}.rowid"
            rank, snippet = f"bm25({t.cjk})", "m.body"
            where.append(f"{t.cjk} MATCH ?")
            params.append(cjk.include)
            if latin.exclude:  # "東京 -hotel"
                where.append(f"m.id NOT IN (SELECT rowid FROM {t.fts} WHERE {t.fts} MATCH ?)")
                params.append(latin.exclude)
        if cjk.exclude:
            where.append(f"m.id NOT IN (SELECT rowid FROM {t.cjk} WHERE {t.cjk} MATCH ?)")
            params.append(cjk.exclude)
        return TextPlan(
            source=source,
            where=tuple(where),
            params=tuple(params),
            rank=rank,
            snippet=snippet,
            match=match or cjk.include,
            cjk_words=cjk.words,
        )


def cjk_snippet(body: str, words: tuple[str, ...], *, context: int = 40) -> str:
    """A snippet around the first of the words found in the body, highlighted like snippet()."""
    start_mark, end_mark = HIGHLIGHT
    found = [(body.find(word), word) for word in words if word and word in body]
    if not found:
        return body[: context * 3]
    at, word = min(found)
    before = body[max(0, at - context) : at]
    after = body[at + len(word) : at + len(word) + context]
    prefix = "… " if at > context else ""
    suffix = " …" if at + len(word) + context < len(body) else ""
    return f"{prefix}{before}{start_mark}{word}{end_mark}{after}{suffix}"


def _index_cjk(conn: sqlite3.Connection, rowid: int, row: dict[str, Any]) -> None:
    """Replace one email's character pairs in mail_cjk (none when it has no CJK text)."""
    conn.execute("DELETE FROM mail_cjk WHERE rowid = ?", (rowid,))
    text = " ".join(
        str(row[k] or "")
        for k in ("subject", "from_text", "recipients_text", "body", "attachment_names")
    )
    pairs = cjk_pairs(text)
    if pairs:
        conn.execute("INSERT INTO mail_cjk (rowid, text) VALUES (?, ?)", (rowid, pairs))


def fold(value: str | None) -> str:
    """Lowercase without accents ("Élodie" -> "elodie"), for matching names in any script.

    SQLite's own lower() and LIKE only fold ASCII letters.
    """
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def exact_address(text: str) -> str | None:
    """The address in "Jane <jane@x.com>", "Jane ‹jane@x.com›" or "jane@x.com", if any."""
    match = _BRACKETED_ADDRESS.search(text)
    if match:
        return match.group(1).lower()
    text = text.strip().lower()
    if "@" in text and not text.startswith("@") and " " not in text:
        return text.strip("<>‹›")
    return None


def clean_address(value: str | None) -> str:
    """A plain addr-spec, lowercased; "" for anything else (URLs, quoted junk, no @)."""
    value = (value or "").strip().lower()
    return value if _PLAIN_ADDRESS.fullmatch(value) else ""


# ----- helpers -----


def migrate(conn: sqlite3.Connection, migrations: tuple[str, ...] = _MIGRATIONS) -> None:
    """Each step commits together with its version number. A step that fails or is killed
    leaves the index at the previous version (the web service then waits for it), and the
    next sync runs the step again from the start."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for number, script in enumerate(migrations[version:], start=version + 1):
        try:
            conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def _filters(query: MailQuery) -> tuple[list[str], list[Any]]:
    where: list[str] = []
    params: list[Any] = []
    if query.sender and query.sender.strip():
        sender = query.sender.strip()
        address = exact_address(sender)
        if address:
            where.append("m.from_addr = ?")
            params.append(address)
        else:
            sender = sender.lstrip("@")
            where.append(
                "(m.from_addr LIKE ? ESCAPE '\\' OR sift_fold(m.from_name) LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%{escape_like(sender.lower())}%", f"%{escape_like(fold(sender))}%"])
    if query.recipient and query.recipient.strip():
        recipient = query.recipient.strip()
        address = exact_address(recipient)
        where.append("sift_fold(m.recipients_text) LIKE ? ESCAPE '\\'")
        needle = f"<{address}>" if address else fold(recipient.lstrip("@"))
        params.append(f"%{escape_like(needle)}%")
    if query.after is not None:
        where.append("m.date >= ?")
        params.append(to_ms(query.after))
    if query.before is not None:
        where.append("m.date < ?")
        params.append(to_ms(query.before))
    if query.account:
        where.append("m.account_id = ?")
        params.append(query.account)
    if query.accounts is not None:
        where.append(f"m.account_id IN ({', '.join('?' * len(query.accounts)) or 'NULL'})")
        params.extend(query.accounts)
    if query.has_attachment is not None:
        where.append("m.has_attachments = ?")
        params.append(int(query.has_attachment))
    if query.from_me is not None:
        where.append("m.is_from_me = ?")
        params.append(int(query.from_me))
    if query.category:
        where.append("m.category = ?")
        params.append(query.category)
    if query.exclude_promotions:
        where.append("m.category IS NOT 'promotions'")
    return where, params


def where_sql(where: list[str]) -> str:
    return ("WHERE " + " AND ".join(where)) if where else ""


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row(account_id: str, item: MailItem, now: int, body_max: int) -> dict[str, Any]:
    sender = _clean_person(item.sender or Address(name="", email=""))
    to = [_clean_person(a) for a in item.to[:100]]
    cc = [_clean_person(a) for a in item.cc[:100]]
    return {
        "account_id": account_id,
        "provider_id": item.provider_id,
        "thread_id": item.thread_id,
        "message_id": item.message_id,
        "date": to_ms(item.date),
        "from_name": sender.name,
        "from_addr": sender.email,
        "from_text": f"{sender.name} {sender.email}".strip(),
        "to_json": _addresses_json(to),
        "cc_json": _addresses_json(cc),
        "recipients_text": ", ".join(_bracketed(a) for a in [*to, *cc] if a.name or a.email)[:4000],
        "subject": sanitize_line(item.subject),
        # A forward keeps the message it forwards; a reply loses its quoted history.
        "body": sanitize_text(
            item.body,
            min(body_max, PROMOTION_BODY_MAX_CHARS) if item.category == "promotions" else body_max,
            forwarded=is_forward_subject(item.subject),
        ),
        "folder": item.folder,
        "labels": json.dumps(item.labels),
        "attachment_names": "\n".join(sanitize_line(n, 200) for n in item.attachment_names[:50]),
        "has_attachments": int(item.has_attachments or bool(item.attachment_names)),
        # Only the provider's own signal (Sent folder or label): a From header can be forged.
        "is_from_me": int(item.is_from_me),
        "unread": None if item.unread is None else int(item.unread),
        "category": item.category if item.category in CATEGORIES else None,
        "indexed_at": now,
    }


def _clean_person(address: Address) -> Address:
    """Display names get the same cleaning as subjects (links, codes); addresses must be plain."""
    return Address(name=sanitize_line(address.name, 200), email=clean_address(address.email))


def _bracketed(address: Address) -> str:
    """ "Name <addr>" with the brackets even without a name, so "<addr>" finds it exactly."""
    return f"{address.name} <{address.email}>".strip() if address.email else address.name


def _addresses_json(addresses: list[Address]) -> str:
    return json.dumps(
        [{"name": a.name, "email": a.email} for a in addresses[:100] if a.name or a.email],
        ensure_ascii=False,
    )


def _addresses(value: str) -> list[Address]:
    try:
        return [
            Address(name=a.get("name", ""), email=a.get("email", "")) for a in json.loads(value)
        ]
    except (ValueError, TypeError, AttributeError):
        return []


def _hit(row: sqlite3.Row) -> MailHit:
    try:
        labels = json.loads(row["labels"])
    except ValueError:
        labels = []
    attachments = row["attachment_names"]
    return MailHit(
        id=row["id"],
        account_id=row["account_id"],
        date=from_ms(row["date"]) or datetime.fromtimestamp(0, UTC),
        sender=Address(name=row["from_name"], email=row["from_addr"]),
        to=_addresses(row["to_json"]),
        cc=_addresses(row["cc_json"]),
        subject=row["subject"],
        snippet=" ".join((row["snip"] or "").split()),
        folder=row["folder"],
        labels=labels if isinstance(labels, list) else [],
        attachment_names=attachments.split("\n") if attachments else [],
        thread_id=row["thread_id"],
        from_me=bool(row["is_from_me"]),
        provider_id=row["provider_id"],
        category=row["category"],
    )


def _dedupe(rows: list[sqlite3.Row], limit: int) -> list[MailHit]:
    seen: set[str] = set()
    hits: list[MailHit] = []
    for row in rows:
        if row["dedupe_key"] in seen:
            continue
        seen.add(row["dedupe_key"])
        hits.append(_hit(row))
        if len(hits) >= limit:
            break
    return hits


def period(when: datetime, group_by: str, tz: tzinfo) -> str:
    local = when.astimezone(tz)
    if group_by == "year":
        return f"{local:%Y}"
    if group_by == "month":
        return f"{local:%Y-%m}"
    if group_by == "week":
        year, week, _ = local.isocalendar()
        return f"{year}-W{week:02d}"
    return f"{local:%Y-%m-%d}"


def to_ms(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    try:
        ms = int(value.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        ms = MAX_DATE_MS if value.year > 1970 else MIN_DATE_MS
    return min(max(ms, MIN_DATE_MS), MAX_DATE_MS)


def from_ms(value: int | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(min(max(value, MIN_DATE_MS), MAX_DATE_MS) / 1000, UTC)


def share_with_group(path: Path) -> None:
    """Create the database file 0660 when its directory is group-shared (setgid)."""
    if not path.parent.stat().st_mode & stat.S_ISGID:
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o660)
    try:
        os.fchmod(fd, 0o660)  # the umask may have removed the group bits
    finally:
        os.close(fd)


def add_functions(conn: sqlite3.Connection) -> None:
    conn.create_function("sift_fold", 1, fold, deterministic=True)
    conn.create_function("sift_cjk_pairs", 1, _sql_cjk_pairs, deterministic=True)


def _sql_cjk_pairs(text: str | None) -> str:
    return cjk_pairs(text or "")


def _now_ms() -> int:
    return int(time.time() * 1000)
