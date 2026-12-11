"""SQLite persistence: the source of truth for conversations and messages."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import aiosqlite

MessageRole = Literal["user", "assistant"]
MessageStatus = Literal["streaming", "complete", "cancelled", "error", "interrupted"]

_SCHEMA_V1 = """
CREATE TABLE conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    sdk_session_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE TABLE messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('streaming', 'complete', 'cancelled', 'error', 'interrupted')),
    client_message_id TEXT,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE INDEX idx_messages_conversation ON messages(conversation_id, created_at);
CREATE UNIQUE INDEX idx_messages_client_id
    ON messages(conversation_id, client_message_id) WHERE client_message_id IS NOT NULL;
CREATE INDEX idx_conversations_updated ON conversations(updated_at DESC);
"""

_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1,)


@dataclass(frozen=True, slots=True)
class ConversationRow:
    id: str
    title: str
    sdk_session_id: str | None
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class ConversationSummaryRow:
    id: str
    title: str
    created_at: int
    updated_at: int
    preview: str


@dataclass(frozen=True, slots=True)
class MessageRow:
    id: str
    conversation_id: str
    turn_id: str
    role: MessageRole
    text: str
    status: MessageStatus
    client_message_id: str | None
    meta: dict[str, Any]
    created_at: int


@dataclass(frozen=True, slots=True)
class TurnRecords:
    turn_id: str
    conversation_id: str
    user_message_id: str
    assistant_message_id: str


class Store:
    """One connection guarded by a lock. Load is a single user, so this is plenty."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self._lock = asyncio.Lock()

    @classmethod
    async def open(cls, path: Path) -> Store:
        conn = await aiosqlite.connect(path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        for pragma in (
            "PRAGMA journal_mode=WAL",
            "PRAGMA foreign_keys=ON",
            "PRAGMA busy_timeout=5000",
            "PRAGMA synchronous=NORMAL",
        ):
            await conn.execute(pragma)
        store = cls(conn)
        await store._migrate()
        return store

    async def close(self) -> None:
        await self._conn.close()

    async def _migrate(self) -> None:
        async with self._lock:
            row = await (await self._conn.execute("PRAGMA user_version")).fetchone()
            version = int(row[0])
            for index, script in enumerate(_MIGRATIONS, start=1):
                if version >= index:
                    continue
                await self._conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _split_sql(script):
                        await self._conn.execute(statement)
                    await self._conn.execute(f"PRAGMA user_version={index}")
                    await self._conn.execute("COMMIT")
                except BaseException:
                    await self._conn.execute("ROLLBACK")
                    raise

    async def sweep_stale_streaming(self) -> int:
        """Mark messages left 'streaming' by a crash or restart as 'interrupted'."""
        async with self._lock:
            cursor = await self._conn.execute(
                "UPDATE messages SET status = 'interrupted' WHERE status = 'streaming'"
            )
            return cursor.rowcount

    async def find_turn_by_client_message_id(
        self, conversation_id: str, client_message_id: str
    ) -> TurnRecords | None:
        async with self._lock:
            row = await (
                await self._conn.execute(
                    "SELECT id, turn_id FROM messages"
                    " WHERE conversation_id = ? AND client_message_id = ?",
                    (conversation_id, client_message_id),
                )
            ).fetchone()
            if row is None:
                return None
            assistant = await (
                await self._conn.execute(
                    "SELECT id FROM messages WHERE turn_id = ? AND role = 'assistant'",
                    (row["turn_id"],),
                )
            ).fetchone()
        return TurnRecords(
            turn_id=row["turn_id"],
            conversation_id=conversation_id,
            user_message_id=row["id"],
            assistant_message_id=assistant["id"] if assistant else "",
        )

    async def begin_turn(
        self,
        *,
        conversation_id: str,
        turn_id: str,
        user_message_id: str,
        assistant_message_id: str,
        user_text: str,
        client_message_id: str,
        client_context: dict[str, Any],
        title_if_new: str,
        now_ms: int,
        scope: list[dict[str, Any]] | None = None,
    ) -> TurnRecords:
        """In one transaction: create the conversation if needed, store the user message,
        and add an empty 'streaming' assistant placeholder."""
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                exists = await (
                    await self._conn.execute(
                        "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
                    )
                ).fetchone()
                if exists is None:
                    await self._conn.execute(
                        "INSERT INTO conversations (id, title, sdk_session_id, created_at,"
                        " updated_at) VALUES (?, ?, NULL, ?, ?)",
                        (conversation_id, title_if_new, now_ms, now_ms),
                    )
                else:
                    await self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now_ms, conversation_id),
                    )
                await self._conn.execute(
                    "INSERT INTO messages (id, conversation_id, turn_id, role, text, status,"
                    " client_message_id, meta, created_at)"
                    " VALUES (?, ?, ?, 'user', ?, 'complete', ?, ?, ?)",
                    (
                        user_message_id,
                        conversation_id,
                        turn_id,
                        user_text,
                        client_message_id,
                        json.dumps(
                            {"client_context": client_context}
                            | ({"scope": scope} if scope is not None else {})
                        ),
                        now_ms,
                    ),
                )
                await self._conn.execute(
                    "INSERT INTO messages (id, conversation_id, turn_id, role, text, status,"
                    " client_message_id, meta, created_at)"
                    " VALUES (?, ?, ?, 'assistant', '', 'streaming', NULL, '{}', ?)",
                    (assistant_message_id, conversation_id, turn_id, now_ms),
                )
                await self._conn.execute("COMMIT")
            except BaseException:
                await self._conn.execute("ROLLBACK")
                raise
        return TurnRecords(
            turn_id=turn_id,
            conversation_id=conversation_id,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
        )

    async def finish_assistant(
        self,
        *,
        message_id: str,
        conversation_id: str,
        text: str,
        status: MessageStatus,
        meta: dict[str, Any],
        session_id: str | None,
        now_ms: int,
    ) -> None:
        async with self._lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                await self._conn.execute(
                    "UPDATE messages SET text = ?, status = ?, meta = ? WHERE id = ?",
                    (text, status, json.dumps(meta, default=str), message_id),
                )
                if session_id:
                    await self._conn.execute(
                        "UPDATE conversations SET updated_at = ?, sdk_session_id = ? WHERE id = ?",
                        (now_ms, session_id, conversation_id),
                    )
                else:
                    await self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now_ms, conversation_id),
                    )
                await self._conn.execute("COMMIT")
            except BaseException:
                await self._conn.execute("ROLLBACK")
                raise

    async def get_conversation(self, conversation_id: str) -> ConversationRow | None:
        async with self._lock:
            row = await (
                await self._conn.execute(
                    "SELECT id, title, sdk_session_id, created_at, updated_at"
                    " FROM conversations WHERE id = ?",
                    (conversation_id,),
                )
            ).fetchone()
        if row is None:
            return None
        return ConversationRow(
            id=row["id"],
            title=row["title"],
            sdk_session_id=row["sdk_session_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def list_conversations(
        self, *, limit: int = 50, before_ms: int | None = None
    ) -> list[ConversationSummaryRow]:
        async with self._lock:
            rows = await (
                await self._conn.execute(
                    "SELECT c.id, c.title, c.created_at, c.updated_at,"
                    " (SELECT m.text FROM messages m"
                    "   WHERE m.conversation_id = c.id AND m.text != ''"
                    "   ORDER BY m.created_at DESC, m.rowid DESC LIMIT 1) AS preview"
                    " FROM conversations c"
                    " WHERE (? IS NULL OR c.updated_at < ?)"
                    " ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?",
                    (before_ms, before_ms, limit),
                )
            ).fetchall()
        return [
            ConversationSummaryRow(
                id=row["id"],
                title=row["title"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                preview=row["preview"] or "",
            )
            for row in rows
        ]

    async def list_messages(self, conversation_id: str) -> list[MessageRow]:
        async with self._lock:
            rows = await (
                await self._conn.execute(
                    "SELECT id, conversation_id, turn_id, role, text, status,"
                    " client_message_id, meta, created_at FROM messages"
                    " WHERE conversation_id = ? ORDER BY created_at, rowid",
                    (conversation_id,),
                )
            ).fetchall()
        return [_message_row(row) for row in rows]

    async def get_message(self, conversation_id: str, message_id: str) -> MessageRow | None:
        async with self._lock:
            row = await (
                await self._conn.execute(
                    "SELECT id, conversation_id, turn_id, role, text, status,"
                    " client_message_id, meta, created_at FROM messages"
                    " WHERE id = ? AND conversation_id = ?",
                    (message_id, conversation_id),
                )
            ).fetchone()
        return _message_row(row) if row is not None else None

    async def delete_conversation(self, conversation_id: str) -> tuple[bool, str | None]:
        """Returns (found, sdk_session_id) so the caller can delete transcript files."""
        async with self._lock:
            row = await (
                await self._conn.execute(
                    "SELECT sdk_session_id FROM conversations WHERE id = ?", (conversation_id,)
                )
            ).fetchone()
            if row is None:
                return False, None
            await self._conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        return True, row["sdk_session_id"]

    async def ping(self) -> None:
        async with self._lock:
            await (await self._conn.execute("SELECT 1")).fetchone()


def _message_row(row: Any) -> MessageRow:
    return MessageRow(
        id=row["id"],
        conversation_id=row["conversation_id"],
        turn_id=row["turn_id"],
        role=row["role"],
        text=row["text"],
        status=row["status"],
        client_message_id=row["client_message_id"],
        meta=json.loads(row["meta"] or "{}"),
        created_at=row["created_at"],
    )


def _split_sql(script: str) -> list[str]:
    return [part.strip() for part in script.split(";") if part.strip()]
