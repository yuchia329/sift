"""vectors.db: one vector per piece of text, and the search over them.

Written by the sync job (sift-sync), read by the web service through the sift-mail group,
like the mail index. A vector belongs to an item of a source ("mail": a mail_messages id;
later chats and media), and a long item has several parts; an item scores as its best part.

Vectors are stored as int8 (each unit-length float times 127): 1 KB each, and the scores
stay within about 1% of float32. The reader keeps every vector of a source in memory (an
int8 matrix, about 120 MB for 120,000 vectors) and reloads it when the sync job has
written, at most once a minute.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..mail.index import migrate, share_with_group
from .model import DIMS

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

_MIGRATIONS: tuple[str, ...] = (
    """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE items (
    source TEXT NOT NULL,
    item INTEGER NOT NULL,
    stamp INTEGER NOT NULL,  -- the source's own change marker (mail: indexed_at)
    digest TEXT NOT NULL,    -- hash of the text that was embedded
    PRIMARY KEY (source, item)
) WITHOUT ROWID;
CREATE TABLE vectors (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    item INTEGER NOT NULL,
    part INTEGER NOT NULL,
    vec BLOB NOT NULL,
    UNIQUE (source, item, part)
);
""",
)

RELOAD_EVERY_S = 60.0
_BLOCK = 16_384  # rows scored at a time (64 MB of float32)


def quantize(vectors: np.ndarray) -> np.ndarray:
    import numpy as np

    return np.clip(np.rint(vectors * 127.0), -127, 127).astype(np.int8)


class VectorWriter:
    """The sync job's side. Not thread-safe: one sync at a time holds the lock."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @classmethod
    def open(cls, path: Path, model_id: str) -> VectorWriter:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        share_with_group(path)
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            migrate(conn, _MIGRATIONS)
            row = conn.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
            if row is None or row[0] != model_id:
                # Vectors from another model cannot be compared with this one's: start over.
                conn.executescript(
                    "BEGIN; DELETE FROM vectors; DELETE FROM items;"
                    " INSERT OR REPLACE INTO meta VALUES ('model', "
                    + _quote(model_id)
                    + "); COMMIT;"
                )
        except BaseException:
            conn.close()
            raise
        return cls(conn)

    def known(self, source: str) -> dict[int, tuple[int, str]]:
        """{item: (stamp, digest)} for every item of the source that has vectors."""
        return {
            item: (stamp, digest)
            for item, stamp, digest in self._conn.execute(
                "SELECT item, stamp, digest FROM items WHERE source = ?", (source,)
            )
        }

    def put(self, source: str, entries: Iterable[tuple[int, int, str, np.ndarray]]) -> int:
        """Replace the vectors of each (item, stamp, digest, vectors) in one transaction."""
        count = 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for item, stamp, digest, vectors in entries:
                self._conn.execute(
                    "DELETE FROM vectors WHERE source = ? AND item = ?", (source, item)
                )
                self._conn.executemany(
                    "INSERT INTO vectors (source, item, part, vec) VALUES (?, ?, ?, ?)",
                    [
                        (source, item, part, row.tobytes())
                        for part, row in enumerate(quantize(vectors))
                    ],
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?)",
                    (source, item, stamp, digest),
                )
                count += 1
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return count

    def restamp(self, source: str, stamps: dict[int, int]) -> None:
        """Items whose source row changed but whose text did not."""
        if stamps:
            with self._conn:
                self._conn.executemany(
                    "UPDATE items SET stamp = ? WHERE source = ? AND item = ?",
                    [(stamp, source, item) for item, stamp in stamps.items()],
                )

    def move(self, source: str, moves: dict[int, int]) -> int:
        """Give the vectors of old items to new items with the same text ({old: new}): a
        re-imported chat gets new chunk ids, and its unchanged stretches keep their vectors."""
        if not moves:
            return 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for old, new in moves.items():
                self._conn.execute(
                    "DELETE FROM vectors WHERE source = ? AND item = ?", (source, new)
                )
                self._conn.execute("DELETE FROM items WHERE source = ? AND item = ?", (source, new))
                self._conn.execute(
                    "UPDATE vectors SET item = ? WHERE source = ? AND item = ?", (new, source, old)
                )
                self._conn.execute(
                    "UPDATE items SET item = ? WHERE source = ? AND item = ?", (new, source, old)
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return len(moves)

    def remove(self, source: str, items: Iterable[int]) -> int:
        ids = [(source, item) for item in items]
        if not ids:
            return 0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany("DELETE FROM vectors WHERE source = ? AND item = ?", ids)
            self._conn.executemany("DELETE FROM items WHERE source = ? AND item = ?", ids)
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return len(ids)

    def count(self, source: str) -> int:
        return self._conn.execute(
            "SELECT count(*) FROM items WHERE source = ?", (source,)
        ).fetchone()[0]

    def marks(self, prefix: str) -> dict[str, str]:
        """{key without the prefix: value} of the meta rows whose key starts with prefix."""
        return {
            key[len(prefix) :]: value
            for key, value in self._conn.execute(
                "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
            )
        }

    def set_marks(self, prefix: str, values: dict[str, str | None]) -> None:
        """Store (or, for None, delete) meta rows prefix + key."""
        if not values:
            return
        with self._conn:
            for key, value in values.items():
                if value is None:
                    self._conn.execute("DELETE FROM meta WHERE key = ?", (prefix + key,))
                else:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO meta VALUES (?, ?)", (prefix + key, value)
                    )

    def close(self) -> None:
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.Error:
            pass
        self._conn.close()


@dataclass(slots=True)
class _Matrix:
    items: np.ndarray  # int64, one per vector
    vectors: np.ndarray  # int8 (n, DIMS)


class VectorReader:
    """The web service's side: thread-safe, read-only, reloads when the file changed."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._matrices: dict[str, _Matrix] = {}
        self._version: int | None = None
        self._checked_at: float | None = None
        self.model_id: str | None = None

    def count(self, source: str) -> int:
        """Items of the source with vectors (cheap: no vectors are loaded)."""
        with self._lock:
            self._maybe_refresh()
            if self._conn is None:
                return 0
            try:
                return self._conn.execute(
                    "SELECT count(*) FROM items WHERE source = ?", (source,)
                ).fetchone()[0]
            except sqlite3.Error:
                return 0

    def marks(self, prefix: str) -> dict[str, str]:
        """Like VectorWriter.marks, read-only."""
        with self._lock:
            self._maybe_refresh()
            if self._conn is None:
                return {}
            try:
                rows = self._conn.execute(
                    "SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                    (len(prefix), prefix),
                ).fetchall()
            except sqlite3.Error:
                return {}
        return {key[len(prefix) :]: value for key, value in rows}

    def search(
        self,
        source: str,
        query: np.ndarray,
        *,
        among: Iterable[int] | None = None,
        limit: int = 50,
    ) -> list[tuple[int, float]]:
        """The best items by cosine similarity, best first: [(item, score)]. `among`
        restricts the search to those items (the other filters, applied in SQL first)."""
        import numpy as np

        with self._lock:
            matrix = self._load(source)
        if matrix is None or len(matrix.items) == 0:
            return []
        rows = np.arange(len(matrix.items))
        if among is not None:
            wanted = np.fromiter(among, dtype=np.int64)
            rows = rows[np.isin(matrix.items, wanted)]
            if len(rows) == 0:
                return []
        q = np.asarray(query, dtype=np.float32).reshape(-1) / 127.0
        scores = np.empty(len(rows), dtype=np.float32)
        for start in range(0, len(rows), _BLOCK):
            block = rows[start : start + _BLOCK]
            scores[start : start + len(block)] = matrix.vectors[block].astype(np.float32) @ q
        best: dict[int, float] = {}
        # Enough rows to fill `limit` items even when every item has several parts.
        take = min(len(rows), limit * 4)
        top = (
            np.argpartition(-scores, take - 1)[:take] if take < len(rows) else np.arange(len(rows))
        )
        for i in top[np.argsort(-scores[top])]:
            item = int(matrix.items[rows[i]])
            if item not in best:
                best[item] = float(scores[i])
                if len(best) >= limit:
                    break
        return list(best.items())

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
            self._conn = None
            self._matrices = {}

    # ----- loading -----

    def _maybe_refresh(self) -> None:
        now = self._clock()
        if self._checked_at is None or now - self._checked_at >= RELOAD_EVERY_S:
            self._checked_at = now
            self._refresh()

    def _load(self, source: str) -> _Matrix | None:
        self._maybe_refresh()
        if self._conn is None:
            return None
        if source not in self._matrices:
            self._matrices[source] = self._read(source)
        return self._matrices[source]

    def _refresh(self) -> None:
        if self._conn is None:
            self._conn = _open_readonly(self._path)
            if self._conn is None:
                return
        try:
            version = self._conn.execute("PRAGMA data_version").fetchone()[0]
            if version != self._version:
                self._version = version
                self._matrices = {}  # read again on the next search
                row = self._conn.execute("SELECT value FROM meta WHERE key = 'model'").fetchone()
                self.model_id = row[0] if row else None
        except sqlite3.Error as exc:
            logger.warning("vector store unreadable", exc_info=exc)
            self._conn.close()
            self._conn = None
            self._matrices = {}

    def _read(self, source: str) -> _Matrix:
        import numpy as np

        assert self._conn is not None
        # One pass into preallocated arrays: no second copy of every vector in memory.
        n = self._conn.execute(
            "SELECT count(*) FROM vectors WHERE source = ?", (source,)
        ).fetchone()[0]
        items = np.empty(n, dtype=np.int64)
        vectors = np.empty((n, DIMS), dtype=np.int8)
        filled = 0
        for item, vec in self._conn.execute(
            "SELECT item, vec FROM vectors WHERE source = ? ORDER BY id", (source,)
        ):
            if filled == n or len(vec) != DIMS:
                continue  # written meanwhile, or not a vector of this model: skip
            items[filled] = item
            vectors[filled] = np.frombuffer(vec, dtype=np.int8)
            filled += 1
        return _Matrix(items=items[:filled], vectors=vectors[:filled])


def _open_readonly(path: Path) -> sqlite3.Connection | None:
    try:
        if not path.exists():
            return None
        conn = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False
        )
        conn.execute("PRAGMA busy_timeout=10000")
        if conn.execute("PRAGMA user_version").fetchone()[0] < len(_MIGRATIONS):
            conn.close()
            return None
        return conn
    except (OSError, sqlite3.Error) as exc:
        logger.warning("vector store not accessible", exc_info=exc)
        return None


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
